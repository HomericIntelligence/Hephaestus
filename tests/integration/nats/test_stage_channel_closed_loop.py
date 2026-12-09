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

from typing import Any

import pytest

from hephaestus.nats.failure_models import sha256_hex
from hephaestus.nats.stage_channel import STAGE_STREAM, StageChannel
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
