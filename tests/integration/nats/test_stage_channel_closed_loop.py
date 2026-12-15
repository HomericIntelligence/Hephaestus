"""Closed-loop production probe for the stage-object channel (#3851).

This probe drives the real ``StageChannel.from_js`` production seam and its
production ``NatsStageAdmin`` / ``NatsConsumerAdmin`` / ``NatsStagePullSubscriber``
adapters against a hermetic, file-backed nats-server: a controller-side
write, an independent worker-side read, a worker-side result write, a
control-side result read, idempotent replay, and a restart/reconnect.

Skipped when no nats-server binary is available; set
``HEPHAESTUS_NATS_SERVER_BIN`` to point at one.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hephaestus.fleet import worker_cli
from hephaestus.nats.consumer import NatsConsumerAdmin
from hephaestus.nats.failure_models import sha256_hex
from hephaestus.nats.stage_channel import (
    MAX_OBJECT_BYTES,
    STAGE_STREAM,
    NatsStageAdmin,
    NatsStagePullSubscriber,
    StageChannel,
    StageChannelTimeoutError,
    StageChannelTooLargeError,
)
from tests.integration.nats import harness
from tests.integration.nats.conftest import NatsServerHandle

pytestmark = pytest.mark.integration

_PROMPT_BODY = b"closed-loop controller-owned prompt body (never logged)"
_RESULT_BODY = b"closed-loop worker-owned planning result body (never logged)"


async def _drain(connection: Any) -> None:
    await connection.drain()


async def _write_prompt(url: str, reference: str, digest: str) -> Any:
    connection = await harness.connect(url)
    try:
        js = connection.jetstream()
        channel = StageChannel.from_js(js)
        await channel.prepare()
        return await channel.write(
            reference=reference,
            body=_PROMPT_BODY,
            sha256=digest,
            request_id="req-prompt",
        )
    finally:
        await _drain(connection)


async def _worker_read_and_write_result(url: str, prompt_ref: str, prompt_digest: str) -> str:
    connection = await harness.connect(url)
    try:
        js = connection.jetstream()
        channel = StageChannel.from_js(js)
        body = await channel.read(
            reference=prompt_ref,
            sha256=prompt_digest,
            consumer=f"sw-{prompt_ref}",
        )
        assert body == _PROMPT_BODY
        result_ref = sha256_hex(_RESULT_BODY)[:32]
        result_digest = sha256_hex(_RESULT_BODY)
        view = await channel.write(
            reference=result_ref,
            body=_RESULT_BODY,
            sha256=result_digest,
            request_id="req-result",
        )
        assert view.stream == STAGE_STREAM
        return result_ref
    finally:
        await _drain(connection)


async def _control_read(url: str, result_ref: str, *, consumer: str) -> bytes:
    connection = await harness.connect(url)
    try:
        js = connection.jetstream()
        channel = StageChannel.from_js(js)
        await channel.prepare()
        return await channel.read(
            reference=result_ref,
            sha256=None,
            consumer=consumer,
        )
    finally:
        await _drain(connection)


async def _replay_and_reconnect(url: str, prompt_ref: str, prompt_digest: str) -> None:
    # A replay re-opens a fresh connection: the duplicate write must not
    # re-publish, and the restart must reconnect through the durable stream.
    connection = await harness.connect(url)
    try:
        js = connection.jetstream()
        channel = StageChannel.from_js(js)
        view = await channel.write(
            reference=prompt_ref,
            body=_PROMPT_BODY,
            sha256=prompt_digest,
            request_id="req-prompt",
        )
        assert view.duplicate is True
        body = await channel.read(
            reference=prompt_ref,
            sha256=prompt_digest,
            consumer=f"sw-{prompt_ref}",
        )
        assert body == _PROMPT_BODY
    finally:
        await _drain(connection)


def test_closed_loop_controller_worker_control_restart(
    nats_server: NatsServerHandle,
) -> None:
    """Exercise the full closed loop against a real JetStream server."""
    url = nats_server.url
    prompt_ref = sha256_hex(_PROMPT_BODY)[:32]
    prompt_digest = sha256_hex(_PROMPT_BODY)

    harness.run(_write_prompt(url, prompt_ref, prompt_digest))
    result_ref = harness.run(_worker_read_and_write_result(url, prompt_ref, prompt_digest))
    assert harness.run(_control_read(url, result_ref, consumer="stage-control")) == _RESULT_BODY

    # Idempotent replay and restart/reconnect through fresh connections.
    harness.run(_replay_and_reconnect(url, prompt_ref, prompt_digest))

    # A control-side consumer that recorded an ack must still see its commit:
    # the committed record reads back through the stream after reconnect.
    body = harness.run(_control_read(url, result_ref, consumer="stage-control"))
    assert body == _RESULT_BODY


class _ProductionWorker:
    """Minimal synchronous FleetWorker boundary for the real worker transport."""

    def __init__(self, channel: Any) -> None:
        self.stage_channel = channel

    def run_stage(
        self, message: dict[str, Any], *, prompt_body: bytes, object_channel: Any
    ) -> dict[str, Any]:
        """Publish one result through the adapter supplied by production dispatch."""
        assert prompt_body == _PROMPT_BODY
        result_ref = sha256_hex(_RESULT_BODY)[:32]
        object_channel.write(
            reference=result_ref,
            body=_RESULT_BODY,
            sha256=sha256_hex(_RESULT_BODY),
            request_id="req-result",
        )
        return {"schema": "hi/fleet/stage-result/v1", "resultRef": result_ref}


def test_production_worker_transport_owns_one_live_event_loop(
    nats_server: NatsServerHandle,
) -> None:
    """Connect, read, write, replay, reconnect, and close through worker composition."""
    prompt_ref = sha256_hex(_PROMPT_BODY)[:32]
    prompt_digest = sha256_hex(_PROMPT_BODY)
    harness.run(_write_prompt(nats_server.url, prompt_ref, prompt_digest))
    message = {
        "operation": "run-stage",
        "command": {"promptRef": prompt_ref, "promptSha256": prompt_digest},
    }

    for replay in range(2):
        transport = worker_cli.StageObjectTransport(nats_server.url)
        transport.start()
        try:
            worker: Any = _ProductionWorker(transport.channel)
            result = worker_cli._dispatch(worker, message)
            assert result["resultRef"] == sha256_hex(_RESULT_BODY)[:32]
            if replay == 0:
                # A second synchronous dispatch reuses the same connection and loop.
                assert worker_cli._dispatch(worker, message) == result
        finally:
            transport.close()

    result_ref = sha256_hex(_RESULT_BODY)[:32]
    assert (
        harness.run(_control_read(nats_server.url, result_ref, consumer="control")) == _RESULT_BODY
    )


async def _exact_body_limit(url: str) -> None:
    connection = await harness.connect(url)
    try:
        channel = StageChannel.from_js(connection.jetstream())
        await channel.prepare()
        body = b"x" * MAX_OBJECT_BYTES
        reference = sha256_hex(body)[:32]
        digest = sha256_hex(body)
        view = await channel.write(
            reference=reference,
            body=body,
            sha256=digest,
            request_id="req-exact-128-kib",
        )
        assert view.stream == STAGE_STREAM
        assert await channel.read(reference=reference, sha256=digest, consumer="exact-body") == body
        oversized = body + b"x"
        with pytest.raises(StageChannelTooLargeError):
            await channel.write(
                reference=sha256_hex(oversized)[:32],
                body=oversized,
                sha256=sha256_hex(oversized),
                request_id="req-over-128-kib",
            )
    finally:
        await _drain(connection)


def test_real_server_accepts_exact_body_limit_and_rejects_over_limit(
    nats_server: NatsServerHandle,
) -> None:
    """JetStream accepts 128 KiB plus headers and still rejects a larger body."""
    harness.run(_exact_body_limit(nats_server.url))


class _RecordingConsumerAdmin(NatsConsumerAdmin):
    """Record real consumer lifecycle operations without replacing JetStream."""

    def __init__(self, js: Any) -> None:
        super().__init__(js)
        self.added: list[Any] = []
        self.deleted: list[str] = []
        self.setup_delay_seconds = 0.0

    async def consumer_info(self, stream: str, durable: str) -> Any:
        if self.setup_delay_seconds:
            await asyncio.sleep(self.setup_delay_seconds)
        return await super().consumer_info(stream, durable)

    async def add_consumer(self, stream: str, config: Any) -> None:
        self.added.append(config)
        await super().add_consumer(stream, config)

    async def delete_consumer(self, stream: str, durable: str) -> None:
        self.deleted.append(durable)
        await super().delete_consumer(stream, durable)


class _RecordingMessage:
    """Delegate a real message while recording acknowledgement timing."""

    def __init__(self, message: Any, owner: _RecordingSubscription) -> None:
        self._message = message
        self._owner = owner
        self.subject = message.subject
        self.data = message.data

    async def ack_sync(self) -> None:
        if self._owner.owner.ack_delay_seconds:
            await asyncio.sleep(self._owner.owner.ack_delay_seconds)
        await self._message.ack_sync()


class _RecordingSubscription:
    """Delegate one real pull subscription and record delivered subjects."""

    def __init__(self, subscription: Any, owner: _RecordingPull) -> None:
        self._subscription = subscription
        self.owner = owner

    async def fetch(self, count: int, timeout: float) -> list[_RecordingMessage]:
        if self.owner.force_timeout:
            raise TimeoutError("forced consumer fetch timeout")
        messages = await self._subscription.fetch(count, timeout=timeout)
        self.owner.delivered_subjects.extend(message.subject for message in messages)
        return [_RecordingMessage(message, self) for message in messages]

    async def unsubscribe(self) -> None:
        await self._subscription.unsubscribe()


class _RecordingPull:
    """Use real pull subscriptions with observable delivery and delay seams."""

    def __init__(self, js: Any) -> None:
        self._pull = NatsStagePullSubscriber(js, stream=STAGE_STREAM)
        self.delivered_subjects: list[str] = []
        self.ack_delay_seconds = 0.0
        self.force_timeout = False

    async def pull_subscribe(self, subject: str, durable: str) -> _RecordingSubscription:
        subscription = await self._pull.pull_subscribe(subject, durable)
        return _RecordingSubscription(subscription, self)


class _DelayedStageAdmin(NatsStageAdmin):
    """Delay the real direct-history request at its production adapter boundary."""

    def __init__(self, js: Any) -> None:
        super().__init__(js)
        self.history_delay_seconds = 0.0

    async def get_last_message(self, stream: str, subject: str) -> Any:
        if self.history_delay_seconds:
            await asyncio.sleep(self.history_delay_seconds)
        return await super().get_last_message(stream, subject)


async def _bounded_consumers_reconnect(url: str) -> None:
    old_body = b"older object that a cold target read must not scan"
    target_body = b"target object for the bounded per-reference consumer"
    old_ref = sha256_hex(old_body)[:32]
    target_ref = sha256_hex(target_body)[:32]
    target_subject = f"hephaestus.nats.stage.{target_ref}"

    connection = await harness.connect(url)
    try:
        js = connection.jetstream()
        channel = StageChannel.from_js(js)
        await channel.prepare()
        for reference, body in ((old_ref, old_body), (target_ref, target_body)):
            await channel.write(
                reference=reference,
                body=body,
                sha256=sha256_hex(body),
                request_id=f"req-{reference}",
            )
    finally:
        await _drain(connection)

    delivered: list[str] = []
    for _reconnect in range(2):
        connection = await harness.connect(url)
        try:
            js = connection.jetstream()
            consumers = _RecordingConsumerAdmin(js)
            pull = _RecordingPull(js)
            channel = StageChannel(NatsStageAdmin(js), consumers, pull)
            assert (
                await channel.read(
                    reference=target_ref,
                    sha256=sha256_hex(target_body),
                    consumer="cold-reader",
                )
                == target_body
            )
            durable = f"cold-reader-{target_ref}"
            assert consumers.added[-1].durable_name == durable
            assert consumers.added[-1].filter_subject == target_subject
            assert consumers.deleted == [durable]
            assert await consumers.consumer_info(STAGE_STREAM, durable) is None
            delivered.extend(pull.delivered_subjects)
        finally:
            await _drain(connection)
    assert delivered == [target_subject, target_subject]


def test_real_server_bounds_reference_consumers_across_reconnect(
    nats_server: NatsServerHandle,
) -> None:
    """Cold reads use exact subjects, delete durables, and replay after reconnect."""
    harness.run(_bounded_consumers_reconnect(nats_server.url))


@pytest.mark.parametrize("delayed_operation", ["setup", "ack", "fallback"])
def test_real_server_total_read_deadline(
    nats_server: NatsServerHandle, delayed_operation: str
) -> None:
    """Setup, acknowledgement, and history fallback share one caller deadline."""

    async def scenario() -> None:
        body = f"deadline coverage for {delayed_operation}".encode()
        reference = sha256_hex(body)[:32]
        digest = sha256_hex(body)
        connection = await harness.connect(nats_server.url)
        try:
            js = connection.jetstream()
            admin = _DelayedStageAdmin(js)
            consumers = _RecordingConsumerAdmin(js)
            pull = _RecordingPull(js)
            channel = StageChannel(
                admin,
                consumers,
                pull,
                fetch_timeout_seconds=0.01,
                read_timeout_seconds=0.1,
            )
            await channel.prepare()
            await channel.write(
                reference=reference,
                body=body,
                sha256=digest,
                request_id=f"req-{delayed_operation}",
            )
            if delayed_operation == "setup":
                consumers.setup_delay_seconds = 0.2
            elif delayed_operation == "ack":
                pull.ack_delay_seconds = 0.2
            else:
                pull.force_timeout = True
                admin.history_delay_seconds = 0.2
            with pytest.raises(StageChannelTimeoutError):
                await channel.read(
                    reference=reference,
                    sha256=digest,
                    consumer=f"deadline-{delayed_operation}",
                )
        finally:
            await _drain(connection)

    harness.run(scenario())
