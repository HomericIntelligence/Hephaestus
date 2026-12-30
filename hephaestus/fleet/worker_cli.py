"""Expose the worker through a private allocation-local Unix socket."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any

from hephaestus.cli.localization import text
from hephaestus.cli.utils import add_json_arg, add_version_arg
from hephaestus.errors import boundary_main
from hephaestus.fleet.object_channel import LocalStageObjectChannel
from hephaestus.fleet.request_evidence import read_request_evidence
from hephaestus.fleet.runtime import ContainedRuntime
from hephaestus.fleet.session_output import export_session_output
from hephaestus.fleet.worker import FleetWorker

_MAX_MESSAGE = 1024 * 1024


async def _stage_channel_connection(url: str) -> Any:
    """Connect and provision on the transport-owned event loop.

    Optional imports stay method-local: the ``nats`` extra is only required when
    the serve path builds the stage-object transport. Tests replace this seam.
    """
    import nats as nats_client

    from hephaestus.nats.stage_channel import StageChannel

    connection = await nats_client.connect(url)
    try:
        js = connection.jetstream()
        channel = StageChannel.from_js(js)
        await channel.prepare()
    except BaseException:
        await connection.close()
        raise
    return connection, channel


class StageObjectTransport:
    """Own one NATS connection and one running event loop per serve session."""

    def __init__(self, url: str, *, connection_build: Any = None) -> None:
        """Bind one NATS URL to a lazy connection build."""
        self.url = url
        self._connection_build = (
            connection_build if connection_build is not None else _stage_channel_connection
        )
        self.channel: Any = None
        self.connection: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop, ready: threading.Event) -> None:
        """Run and finally close the one loop that owns every NATS operation."""
        asyncio.set_event_loop(loop)
        ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def _submit(self, operation: Any) -> Any:
        """Run one coroutine on the transport loop from the synchronous worker."""
        loop = self._loop
        if loop is None:
            operation.close()
            raise RuntimeError("stage transport is not running")
        return asyncio.run_coroutine_threadsafe(operation, loop).result()

    def start(self) -> None:
        """Start the loop, then connect and provision on that same loop."""
        if self._loop is not None:
            raise RuntimeError("stage transport is already running")
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        thread = threading.Thread(
            target=self._run_loop,
            args=(loop, ready),
            name="fleet-stage-nats",
            daemon=True,
        )
        self._loop = loop
        self._loop_thread = thread
        thread.start()
        ready.wait()
        try:
            connection, channel = self._submit(self._connection_build(self.url))
            self.connection = connection
            self.channel = AsyncStageChannelAdapter(channel, loop=loop)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Close NATS on its owning loop, then stop and join that loop."""
        connection, self.connection = self.connection, None
        self.channel = None
        loop, self._loop = self._loop, None
        thread, self._loop_thread = self._loop_thread, None
        try:
            if connection is not None and loop is not None:
                # Keep the owning loop alive until connection teardown completes.
                future = asyncio.run_coroutine_threadsafe(connection.close(), loop)
                future.result()
        finally:
            if loop is not None and thread is not None:
                loop.call_soon_threadsafe(loop.stop)
                thread.join()


async def _await_with_deadline(operation: Any, timeout: float | None) -> Any:
    """Await one channel operation, applying the caller's deadline."""
    if timeout is None:
        return await operation
    return await asyncio.wait_for(operation, timeout)


class AsyncStageChannelAdapter:
    """Sync adapter over the async stage-object channel.

    The production channel (``hephaestus.nats.stage_channel.StageChannel``) is
    injected by the deployment; this adapter bridges it into the sync serve
    loop. Bodies cross hosts only through this private channel.
    """

    def __init__(self, channel: Any, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Bind one async channel to its owning loop or a local test loop."""
        self._channel = channel
        self._loop = loop

    def _run(self, operation: Any, timeout: float | None = None) -> Any:
        """Run on the persistent production loop under the caller's deadline."""
        if self._loop is None:
            # Direct channel fakes do not own a NATS connection. Production
            # transport always supplies its long-lived loop.
            return asyncio.run(_await_with_deadline(operation, timeout))
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        """Read one body through the async channel."""
        body = self._run(self._channel.read(reference=reference, sha256=sha256, consumer=consumer))
        return body if isinstance(body, bytes) else bytes(body)

    def write(
        self,
        *,
        reference: str,
        body: bytes,
        sha256: str,
        request_id: str,
        timeout: float | None = None,
    ) -> Any:
        """Publish one body through the async channel under a deadline."""
        return self._run(
            self._channel.write(
                reference=reference,
                body=body,
                sha256=sha256,
                request_id=request_id,
                timeout=timeout,
            ),
            timeout=timeout,
        )


def _stage_consumer_id(reference: str) -> str:
    """Return the bounded worker consumer identity for one stage object."""
    consumer = f"sw-{reference}"
    if len(consumer) > 128 or not consumer[0].isalnum():
        raise ValueError("stage consumer identity is out of bound")
    return consumer


def exchange(state_dir: Path, message: dict[str, Any], *, timeout: float = 40) -> dict[str, Any]:
    """Send one bounded request through the private local worker socket."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("invalid_timeout")
    deadline = time.monotonic() + timeout
    data = (json.dumps(message) + "\n").encode()
    if len(data) > _MAX_MESSAGE:
        raise ValueError("message_limit")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_remaining_timeout(deadline))
        connection.connect(str(state_dir / "worker.sock"))
        connection.settimeout(_remaining_timeout(deadline))
        connection.sendall(data)
        response = _receive_response(connection, deadline)
        if not response.endswith(b"\n") or len(response) > _MAX_MESSAGE:
            raise ValueError("invalid_response")
        result = json.loads(response)
        if not isinstance(result, dict):
            raise ValueError("invalid_response")
        return result


def _remaining_timeout(deadline: float) -> float:
    """Retain the caller's total budget across attachment operations."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("worker_exchange_timeout")
    return remaining


def _receive_response(connection: socket.socket, deadline: float) -> bytes:
    """Read one frame without resetting the deadline as bytes arrive."""
    response = bytearray()
    while len(response) <= _MAX_MESSAGE:
        connection.settimeout(_remaining_timeout(deadline))
        chunk = connection.recv(min(65536, _MAX_MESSAGE + 1 - len(response)))
        if not chunk:
            break
        response.extend(chunk)
        if b"\n" in chunk:
            return bytes(response[: response.index(b"\n") + 1])
    return bytes(response)


def _exchange_timeout(message: dict[str, Any]) -> float:
    """Retain the local and cross-host stage deadline contracts."""
    if message.get("operation") != "run-stage":
        return 40.0
    command = message.get("command")
    nested = isinstance(command, dict)
    raw_budgets = command.get("budgets") if isinstance(command, dict) else message.get("budgets")
    budgets = raw_budgets if isinstance(raw_budgets, dict) else {}
    deadline = budgets.get("deadlineSeconds")
    if type(deadline) is int and deadline > 0:
        if nested:
            return float(deadline) + 60.0
        if deadline <= 86_400:
            return float(deadline) + 5.0
    return 120.0 if nested else 40.0


def _dispatch_run_stage(worker: FleetWorker, message: dict[str, Any]) -> dict[str, Any]:
    """Resolve the prompt reference, then dispatch one admitted stage."""
    command = message.get("command")
    if not isinstance(command, dict):
        raise ValueError("run_stage_command_missing")
    channel = getattr(worker, "stage_channel", None)
    adapter = None
    if channel is not None:
        if isinstance(channel, (LocalStageObjectChannel, AsyncStageChannelAdapter)):
            adapter = channel
        else:
            adapter = AsyncStageChannelAdapter(channel)
    injected = message.get("prompt")
    if injected is not None:
        if not isinstance(injected, str) or not injected:
            raise ValueError("run_stage_prompt_missing")
        expected = command.get("promptSha256")
        if not isinstance(expected, str) or not expected:
            raise ValueError("prompt_digest_missing")
        return worker.run_stage(message, prompt_body=injected, object_channel=adapter)
    if adapter is None:
        raise ValueError("stage_channel_unavailable")
    reference = command.get("promptRef")
    if not isinstance(reference, str) or not reference:
        raise ValueError("run_stage_prompt_missing")
    expected = command.get("promptSha256")
    if not isinstance(expected, str) or not expected:
        raise ValueError("prompt_digest_missing")
    body = adapter.read(
        reference=reference,
        sha256=expected,
        consumer=_stage_consumer_id(reference),
    )
    return worker.run_stage(message, prompt_body=body, object_channel=adapter)


def _dispatch(worker: FleetWorker, message: dict[str, Any]) -> dict[str, Any]:
    operation = message.get("operation")
    if operation == "run-stage":
        if not isinstance(message.get("command"), dict):
            return worker.run_stage(message)
        return _dispatch_run_stage(worker, message)
    if operation == "associate-job":
        return worker.associate_job(message)
    if operation == "job-result":
        return worker.jobs.read(message)
    if operation == "inventory":
        return worker.inventory()
    if operation == "events":
        return worker.events(message.get("after", 0), limit=message.get("limit", 500))
    if operation == "requests":
        # Request details belong only on the authenticated private attachment.
        return {
            "requests": [
                item
                for item in worker.pending.values()
                if item["sessionId"] == message.get("targetId")
            ]
        }
    if operation == "request-evidence":
        target_id, request_id = message.get("targetId"), message.get("requestId")
        if (
            not isinstance(target_id, str)
            or not isinstance(request_id, (str, int))
            or isinstance(request_id, bool)
        ):
            raise ValueError("invalid_request")
        return read_request_evidence(worker, target_id, request_id)
    return worker.handle(message)


def serve(worker: FleetWorker) -> None:
    """Process control requests serially while model turns run concurrently."""
    socket_path = worker.journal.directory / "worker.sock"
    socket_path.unlink(missing_ok=True)

    class Handler(socketserver.StreamRequestHandler):
        """Serve one framed command on an allocation-local attachment."""

        def handle(self) -> None:
            """Read and reply to one bounded command."""
            self.request.settimeout(5)
            try:
                data = self.rfile.readline(_MAX_MESSAGE + 1)
                if not data.endswith(b"\n") or len(data) > _MAX_MESSAGE:
                    raise ValueError("message_limit")
                message = json.loads(data)
                if not isinstance(message, dict):
                    raise ValueError("invalid_message")
                result = _dispatch(worker, message)
            except (ValueError, OSError):
                result = {"error": "invalid_request"}
            self.wfile.write((json.dumps(result) + "\n").encode())

    stopped = False

    def stop(_number: int, _frame: Any) -> None:
        nonlocal stopped
        stopped = True

    previous = {number: signal.signal(number, stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        with socketserver.UnixStreamServer(str(socket_path), Handler) as server:
            os.chmod(socket_path, 0o600)
            server.timeout = 0.2
            while not stopped:
                server.handle_request()
                worker.poll()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        socket_path.unlink(missing_ok=True)


def _serve(args: argparse.Namespace) -> int:
    """Start the worker and the stage-object transport, then serve."""
    options = vars(args).copy()
    options.pop("operation")
    options.pop("json")
    contained_config = options.pop("contained_config")
    codex_bin = options.pop("codex_bin")
    nats_url = options.pop("nats_url")
    options["provider_command"] = None if codex_bin is None else [codex_bin]
    worker = FleetWorker(**options)
    runtime = ContainedRuntime(worker, contained_config) if contained_config is not None else None
    transport = None
    try:
        if nats_url:
            transport = StageObjectTransport(nats_url)
            transport.start()
            worker.stage_channel = transport.channel
        if runtime is None:
            worker.start()
        else:
            runtime.start()
        serve(worker)
    finally:
        if runtime is None:
            worker.close()
        else:
            runtime.close()
        if transport is not None:
            transport.close()
    return 0


def _export_output(args: argparse.Namespace) -> int:
    try:
        result = export_session_output(
            args.state_dir, args.session_id, args.generation, args.output
        )
    except (ValueError, OSError):
        print(json.dumps({"error": "session_output_unavailable"}))
        return 1
    print(json.dumps(result))
    return 0


def _attach(args: argparse.Namespace) -> int:
    """Forward attach operations, including the local flattened stage message."""
    if args.operation == "run-stage":
        data = sys.stdin.buffer.read(_MAX_MESSAGE + 1)
        if len(data) > _MAX_MESSAGE:
            raise ValueError("message_limit")
        message = json.loads(data)
        if not isinstance(message, dict) or message.get("operation") != "run-stage":
            raise ValueError("invalid_message")
        print(json.dumps(exchange(args.state_dir, message, timeout=_exchange_timeout(message))))
        return 0
    for line in sys.stdin:
        message = json.loads(line)
        print(json.dumps(exchange(args.state_dir, message)), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run hephaestus-fleet-worker through the shared console-script boundary.

    The boundary reports a failure with one exit code and one stderr line.
    A usage error still exits 2 from argparse.
    """
    return boundary_main(_run, argv)


def _run(argv: list[str] | None = None) -> int:
    """Run a private worker or attach through an existing authenticated transport."""
    parser = argparse.ArgumentParser(description=text(__doc__ or ""))
    add_json_arg(parser)
    add_version_arg(parser)
    subcommands = parser.add_subparsers(dest="operation", required=True)
    serving = subcommands.add_parser("serve")
    for name in ("state-dir", "workspace-root", "codex-home"):
        serving.add_argument(f"--{name}", required=True, type=Path)
    for name in ("worker-id", "pool-id", "host-id"):
        serving.add_argument(f"--{name}", required=True)
    for name in ("capacity", "generation"):
        serving.add_argument(f"--{name}", required=True, type=int)
    serving.add_argument("--allocation-id")
    serving.add_argument("--codex-bin")
    serving.add_argument("--contained-config", type=Path)
    serving.add_argument("--nats-url")
    exporting = subcommands.add_parser("export-output")
    exporting.add_argument("--state-dir", required=True, type=Path)
    exporting.add_argument("--session-id", required=True)
    exporting.add_argument("--generation", required=True, type=int)
    exporting.add_argument("--output", required=True, type=Path)
    for operation in ("attach", "run-stage", "inventory", "events"):
        command = subcommands.add_parser(operation)
        command.add_argument("--state-dir", required=True, type=Path)
        if operation == "events":
            command.add_argument("--after", type=int, default=0)
    args = parser.parse_args(argv)
    if args.operation == "serve":
        return _serve(args)
    elif args.operation == "export-output":
        return _export_output(args)
    elif args.operation in {"attach", "run-stage"}:
        return _attach(args)
    else:
        print(
            json.dumps(
                exchange(
                    args.state_dir,
                    {"operation": args.operation, "after": getattr(args, "after", 0)},
                )
            )
        )
    return 0
