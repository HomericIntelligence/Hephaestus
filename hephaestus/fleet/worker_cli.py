"""Expose the worker through a private allocation-local Unix socket."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import socket
import socketserver
import sys
import time
from pathlib import Path
from typing import Any

from hephaestus.cli.localization import text
from hephaestus.cli.utils import add_json_arg, add_version_arg
from hephaestus.errors import boundary_main
from hephaestus.fleet.request_evidence import read_request_evidence
from hephaestus.fleet.runtime import ContainedRuntime
from hephaestus.fleet.session_output import export_session_output
from hephaestus.fleet.worker import FleetWorker

_MAX_MESSAGE = 1024 * 1024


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


def _dispatch(worker: FleetWorker, message: dict[str, Any]) -> dict[str, Any]:
    operation = message.get("operation")
    if operation == "run-stage":
        return worker.run_stage(message)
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
    """Forward attach operations, including one bounded private stage message."""
    if args.operation == "run-stage":
        data = sys.stdin.buffer.read(_MAX_MESSAGE + 1)
        if len(data) > _MAX_MESSAGE:
            raise ValueError("message_limit")
        message = json.loads(data)
        if not isinstance(message, dict) or message.get("operation") != "run-stage":
            raise ValueError("invalid_message")
        budgets = message.get("budgets", {})
        deadline = budgets.get("deadlineSeconds") if isinstance(budgets, dict) else None
        timeout = deadline + 5 if type(deadline) is int and 1 <= deadline <= 86_400 else 40
        print(json.dumps(exchange(args.state_dir, message, timeout=timeout)))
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
        options = vars(args).copy()
        options.pop("operation")
        options.pop("json")
        contained_config = options.pop("contained_config")
        codex_bin = options.pop("codex_bin")
        options["provider_command"] = None if codex_bin is None else [codex_bin]
        worker = FleetWorker(**options)
        runtime = (
            ContainedRuntime(worker, contained_config) if contained_config is not None else None
        )
        try:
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
