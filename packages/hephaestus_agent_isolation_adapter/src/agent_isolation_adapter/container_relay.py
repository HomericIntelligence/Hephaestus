"""Container-only runtime and provider-relay entry commands."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import socketserver
import sys
import threading
from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any

from agent_isolation_adapter.relay import _MAX_BODY_BYTES, _NONCE_RE, RelayError, RelayPolicy

_CONTROL_FRAME_LIMIT = 64 * 1024
_CONTAINER_RELAY_PORT = 8080


def _decode_credential_frame(raw: bytes) -> tuple[str, str]:
    """Parse one bounded credential and invocation-token frame."""
    if not raw or len(raw) > _CONTROL_FRAME_LIMIT:
        raise RelayError("relay_config_invalid")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RelayError("relay_config_invalid") from None
    if not isinstance(document, dict) or set(document) != {"credential", "nonce"}:
        raise RelayError("relay_config_invalid")
    credential = document["credential"]
    nonce = document["nonce"]
    if (
        not isinstance(credential, str)
        or not credential
        or any(
            character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
            for character in credential
        )
    ):
        raise RelayError("relay_credential_invalid")
    if not isinstance(nonce, str) or _NONCE_RE.fullmatch(nonce) is None:
        raise RelayError("relay_nonce_invalid")
    return credential, nonce


def _control_socket_path(run_nonce: str) -> str:
    """Return the container-local control socket for one run nonce."""
    if _NONCE_RE.fullmatch(run_nonce) is None:
        raise RelayError("relay_nonce_invalid")
    return f"/tmp/hephaestus-relay-{run_nonce[:24]}.sock"


def _read_control_frame(connection: socket.socket) -> bytes:
    """Read one control frame to EOF with a hard byte limit."""
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = connection.recv(min(4096, _CONTROL_FRAME_LIMIT + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > _CONTROL_FRAME_LIMIT:
            raise RelayError("relay_config_invalid")
    return b"".join(chunks)


def _stop_on_signal(stop: threading.Event, *_args: Any) -> None:
    stop.set()


def _run_container_runtime() -> int:
    """Keep the runtime container available for bounded Podman exec calls."""
    stop = threading.Event()
    signal.signal(signal.SIGTERM, partial(_stop_on_signal, stop))
    signal.signal(signal.SIGINT, partial(_stop_on_signal, stop))
    while not stop.wait(3600):
        pass
    return 0


def _container_policy(environment: Mapping[str, str]) -> RelayPolicy:
    raw_endpoints = environment.get("CODEX_RELAY_ENDPOINTS")
    try:
        endpoints = (
            json.loads(raw_endpoints)
            if raw_endpoints is not None
            else [environment["CODEX_RELAY_ENDPOINT"]]
        )
    except (KeyError, json.JSONDecodeError):
        raise RelayError("relay_config_invalid") from None
    if not isinstance(endpoints, list) or any(not isinstance(item, str) for item in endpoints):
        raise RelayError("relay_config_invalid")
    return RelayPolicy(allowed_endpoints=tuple(endpoints), max_body_bytes=_MAX_BODY_BYTES)


def _run_container_relay(environment: Mapping[str, str]) -> int:
    """Arm through a local control socket, then serve only the internal network."""
    from agent_isolation_adapter.relay_server import RelayServer, _serve_connection

    class ContainerTcpServer(socketserver.ThreadingTCPServer):
        daemon_threads = True
        relay: RelayServer

    class ContainerHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            server = self.server
            if isinstance(server, ContainerTcpServer):
                _serve_connection(self.request, server.relay)

    def stop_server(stop: threading.Event, server: ContainerTcpServer) -> None:
        stop.wait()
        server.shutdown()

    run_nonce = environment.get("CODEX_RELAY_NONCE", "")
    control_path = _control_socket_path(run_nonce)
    policy = _container_policy(environment)
    if os.path.lexists(control_path):
        raise RelayError("relay_socket_bind_failed")
    control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    relay: RelayServer | None = None
    network: ContainerTcpServer | None = None
    stop = threading.Event()
    try:
        control.bind(control_path)
        os.chmod(control_path, 0o600)
        control.listen(1)
        control.settimeout(0.1)
        signal.signal(signal.SIGTERM, partial(_stop_on_signal, stop))
        signal.signal(signal.SIGINT, partial(_stop_on_signal, stop))
        while relay is None and not stop.is_set():
            try:
                connection, _address = control.accept()
            except TimeoutError:
                continue
            with connection:
                connection.settimeout(5.0)
                credential, invocation_token = _decode_credential_frame(
                    _read_control_frame(connection)
                )
                relay = RelayServer(
                    endpoint=policy.allowed_endpoints[0],
                    policy=policy,
                    nonce=invocation_token,
                    credential=credential,
                    socket_path=control_path,
                )
                network = ContainerTcpServer(("0.0.0.0", _CONTAINER_RELAY_PORT), ContainerHandler)
                network.relay = relay
                connection.sendall(b"armed\n")
        if relay is None or network is None:
            return 0
        control.close()
        watcher = threading.Thread(target=stop_server, args=(stop, network), daemon=True)
        watcher.start()
        network.serve_forever(poll_interval=0.05)
        watcher.join(timeout=5.0)
        return 0
    except OSError as exc:
        raise RelayError("relay_socket_bind_failed") from exc
    finally:
        control.close()
        if network is not None:
            network.server_close()
        if relay is not None:
            relay.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(control_path)


def _receive_container_auth(environment: Mapping[str, str], raw: bytes) -> int:
    """Send one validated credential frame through the container-local socket."""
    _decode_credential_frame(raw)
    path = _control_socket_path(environment.get("CODEX_RELAY_NONCE", ""))
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(5.0)
        connection.connect(path)
        connection.sendall(raw)
        connection.shutdown(socket.SHUT_WR)
        response = connection.recv(16)
    except OSError as exc:
        raise RelayError("relay_upstream_unavailable") from exc
    finally:
        connection.close()
    if response != b"armed\n":
        raise RelayError("relay_not_armed")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    stdin_data: bytes | None = None,
) -> int:
    """Run one explicit container role without a shell or credential argument."""
    args = tuple(sys.argv[1:] if argv is None else argv)
    environment = os.environ if environ is None else environ
    try:
        if args == ("runtime",):
            return _run_container_runtime()
        if args == ("relay",):
            return _run_container_relay(environment)
        if args == ("relay", "--receive-auth"):
            raw = (
                sys.stdin.buffer.read(_CONTROL_FRAME_LIMIT + 1)
                if stdin_data is None
                else stdin_data
            )
            return _receive_container_auth(environment, raw)
        raise RelayError("relay_role_invalid")
    except RelayError as exc:
        sys.stderr.write(f"relay: {exc.code}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
