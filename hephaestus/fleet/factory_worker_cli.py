"""Run the long-lived Hephaestus mesh worker for one factory role queue.

The worker reads its Agamemnon bearer token from an explicit private file,
subscribes to one role-addressed factory subject, and processes each dispatch
through the factory supervisor. It uses no ambient environment configuration.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hephaestus.cli.localization import text
from hephaestus.cli.utils import add_json_arg, add_version_arg, emit_json_status
from hephaestus.errors import boundary_main
from hephaestus.fleet.factory_client import AgamemnonFactoryClient
from hephaestus.fleet.factory_contract import WORK_ROLES
from hephaestus.fleet.factory_runner import AgentFactoryStageRunner
from hephaestus.fleet.factory_supervisor import FactoryWorkerSupervisor
from hephaestus.nats.config import NATSConfig
from hephaestus.nats.events import NATSEvent
from hephaestus.nats.subscriber import NATSSubscriberThread

_ROLE_QUEUE_STREAM = "homeric-myrmidon"
_WORKER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_DURABLE_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_MAX_TOKEN_BYTES = 4096
_JOIN_TIMEOUT_SECONDS = 10.0
_HEARTBEAT_INTERVAL_SECONDS = 10.0
_LEDGER_LEASE_SECONDS = 30.0


@dataclass(frozen=True)
class WorkerService:
    """Parts built from one validated operator configuration."""

    supervisor: FactoryWorkerSupervisor
    nats_config: NATSConfig


def _read_token_file(path: Path) -> str:
    """Read one bearer token from a private regular file.

    Args:
        path: Absolute or relative path to the token file.

    Returns:
        The stripped token text.

    Raises:
        ValueError: If the file is a symlink, is not private, or is empty.

    """
    try:
        info = path.lstat()
    except OSError as error:
        raise ValueError("the Agamemnon token file does not exist") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("the Agamemnon token file must be a regular file")
    if info.st_mode & 0o077:
        raise ValueError("the Agamemnon token file must not grant group or other access")
    if info.st_uid != os.getuid():
        raise ValueError("the Agamemnon token file must be owned by the worker user")
    if info.st_size == 0 or info.st_size > _MAX_TOKEN_BYTES:
        raise ValueError("the Agamemnon token file has an invalid size")
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as error:
        raise ValueError("the Agamemnon token file cannot be read") from error
    if not token:
        raise ValueError("the Agamemnon token file is empty")
    return token


def _private_workspace_root(path: Path) -> Path:
    """Return an existing private workspace root directory.

    Args:
        path: Operator-supplied workspace root.

    Returns:
        The resolved directory path.

    Raises:
        ValueError: If the path is not a private owned directory.

    """
    try:
        info = path.lstat()
    except OSError as error:
        raise ValueError("the workspace root does not exist") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("the workspace root must be a directory")
    if info.st_mode & 0o077:
        raise ValueError("the workspace root must not grant group or other access")
    if info.st_uid != os.getuid():
        raise ValueError("the workspace root must be owned by the worker user")
    return path.resolve(strict=True)


def _nats_config(args: argparse.Namespace) -> NATSConfig:
    """Build the role-scoped subscriber configuration from explicit options."""
    durable = args.durable_name or f"mesh-worker-{args.role}-{args.worker_id}"
    if _DURABLE_NAME.fullmatch(durable) is None:
        raise ValueError("the durable consumer name is invalid")
    tls = not args.nats_plaintext
    return NATSConfig(
        enabled=True,
        url=args.nats_url,
        tls=tls,
        allow_plaintext=args.nats_plaintext,
        tls_ca_file=str(args.nats_ca_file) if args.nats_ca_file else None,
        tls_cert_file=str(args.nats_cert_file) if args.nats_cert_file else None,
        tls_key_file=str(args.nats_key_file) if args.nats_key_file else None,
        stream=_ROLE_QUEUE_STREAM,
        subjects=[f"hi.myrmidon.pipeline.{args.role}.task.>"],
        durable_name=durable,
        ack_wait_seconds=float(args.timeout + 300),
        heartbeat_interval_seconds=_HEARTBEAT_INTERVAL_SECONDS,
        ledger_lease_seconds=_LEDGER_LEASE_SECONDS,
    )


def build_service(
    args: argparse.Namespace,
    *,
    client: AgamemnonFactoryClient | None = None,
    runner: AgentFactoryStageRunner | None = None,
) -> WorkerService:
    """Build the supervisor and subscriber configuration without side effects.

    Args:
        args: Parsed ``serve`` arguments.
        client: Optional injected Agamemnon client.
        runner: Optional injected stage runner.

    Returns:
        The worker service parts.

    Raises:
        ValueError: If the configuration is invalid.

    """
    workspace_root = _private_workspace_root(args.workspace_root)
    if client is None:
        token = _read_token_file(args.agamemnon_token_file)
        client = AgamemnonFactoryClient(args.agamemnon_url, token)
    if runner is None:
        runner = AgentFactoryStageRunner(
            agent=args.agent,
            model=args.model,
            timeout=args.timeout,
            protected_paths=tuple(args.protected_path or ()),
        )
    supervisor = FactoryWorkerSupervisor(
        client=client,
        runner=runner,
        worker_id=args.worker_id,
        role=args.role,
        workspace_root=workspace_root,
        lease_seconds=args.lease_seconds,
        heartbeat_interval=args.heartbeat_interval,
    )
    return WorkerService(supervisor=supervisor, nats_config=_nats_config(args))


def _build_subscriber(
    config: NATSConfig, handler: Callable[[NATSEvent], None]
) -> NATSSubscriberThread:
    """Create the production NATS subscriber thread."""
    return NATSSubscriberThread(config=config, handler=handler)


def _wait_for_shutdown(subscriber: NATSSubscriberThread, stop: threading.Event) -> None:
    """Wait until a stop signal arrives or the subscriber stops unexpectedly."""
    while not stop.wait(0.5):
        if not subscriber.is_alive():
            raise RuntimeError("the NATS subscriber stopped unexpectedly")


def _install_stop_handlers(stop: threading.Event) -> None:
    """Map SIGINT and SIGTERM to the local stop event."""
    if threading.current_thread() is not threading.main_thread():
        return

    def _request_stop(signum: int, frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)


def _serve(args: argparse.Namespace) -> int:
    """Run the role supervisor until a termination signal arrives."""
    service = build_service(args)
    subscriber = _build_subscriber(service.nats_config, service.supervisor.handle_event)
    stop = threading.Event()
    _install_stop_handlers(stop)
    subscriber.start()
    try:
        _wait_for_shutdown(subscriber, stop)
    finally:
        subscriber.stop(timeout=_JOIN_TIMEOUT_SECONDS)
    if args.json:
        emit_json_status(
            0,
            role=args.role,
            workerId=args.worker_id,
        )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=text(__doc__ or ""))
    add_json_arg(parser)
    add_version_arg(parser)
    subcommands = parser.add_subparsers(dest="operation", required=True)
    serving = subcommands.add_parser("serve", help=text("Run one factory role worker"))
    serving.add_argument("--role", required=True, choices=sorted(WORK_ROLES))
    serving.add_argument("--worker-id", required=True)
    serving.add_argument("--workspace-root", required=True, type=Path)
    serving.add_argument("--agamemnon-url", required=True)
    serving.add_argument("--agamemnon-token-file", required=True, type=Path)
    serving.add_argument("--nats-url", required=True)
    serving.add_argument("--durable-name")
    serving.add_argument("--nats-plaintext", action="store_true")
    serving.add_argument("--nats-ca-file", type=Path)
    serving.add_argument("--nats-cert-file", type=Path)
    serving.add_argument("--nats-key-file", type=Path)
    serving.add_argument("--agent", default="claude")
    serving.add_argument("--model", default="")
    serving.add_argument("--timeout", type=int, default=3600)
    serving.add_argument("--lease-seconds", type=int, default=300)
    serving.add_argument("--heartbeat-interval", type=float)
    serving.add_argument("--protected-path", action="append", default=[])
    return parser


def _run(argv: list[str] | None = None) -> int:
    """Parse arguments and start the requested worker operation."""
    args = _build_parser().parse_args(argv)
    if args.operation == "serve":
        if _WORKER_ID.fullmatch(args.worker_id) is None:
            raise ValueError("the worker identity is invalid")
        return _serve(args)
    raise ValueError("unsupported operation")


def main(argv: list[str] | None = None) -> int:
    """Run ``hephaestus-mesh-worker`` through the shared console boundary."""
    return boundary_main(_run, argv)


__all__ = ["WorkerService", "build_service", "main"]
