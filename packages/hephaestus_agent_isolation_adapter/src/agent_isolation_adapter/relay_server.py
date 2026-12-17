"""Host-side relay server mode for the isolation-lane provider relay.

The server listens on a nonce-bound unix socket, holds the per-run provider
credential in memory, enforces the HTTPS endpoint allowlist and the body
limit, and forwards guest requests to the provider. The guest never sees
the credential: the guest-side forwarder injects the per-run token, and the
credential is released only through ``ProviderRelay.token_for`` for the
pinned, allowlisted endpoint.

The worker spawns this module as a subprocess; it does not import it:

    python -m agent_isolation_adapter.relay_server

The process reads one JSON configuration document from stdin (socket path,
endpoint, allowlist, body limit, nonce, credential) and expects the writer
to close stdin when the document is complete. It writes ``ready`` to stdout
once the socket file exists, serves until SIGTERM or SIGINT, then removes
the credential from memory and unlinks the socket file. The credential
never appears in argv, the environment, stdout, or logs.

Usage as a library (tests and in-process hosts):

    server = RelayServer(endpoint=..., policy=..., nonce=..., credential=...,
                         socket_path=...)
    server.bind()
    server.serve()  # runs until server.stop() from another thread
    server.close()
"""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import os
import re
import signal
import socket
import socketserver
import stat
import sys
import threading
from collections.abc import Callable
from typing import NamedTuple, Self, cast
from urllib.parse import urlsplit

from agent_isolation_adapter.relay import ProviderRelay, RelayError, RelayPolicy

_CONNECT_TIMEOUT = 10.0
_READ_TIMEOUT = 300.0
_REQUEST_TIMEOUT = 30.0
_MAX_HEAD_BYTES = 64 * 1024
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_TARGET_BYTES = 2048
_MAX_SOCKET_PATH_BYTES = 100
_POLL_INTERVAL = 0.05
_CHUNK = 65536

_TARGET_RE = re.compile(r"/[A-Za-z0-9/_.~-]*\Z")
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9a-zA-Z]+\Z")
_CONTENT_LENGTH_RE = re.compile(r"[0-9]+\Z")
_REASON_RE = re.compile(r"[A-Za-z ]+\Z")
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_VERSIONS = frozenset({"HTTP/1.1", "HTTP/1.0"})
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "expect",
        "keep-alive",
        "proxy-authorization",
        "proxy-authenticate",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# The relay owns these headers on both sides: guest copies never cross to the
# provider, and the credential is injected once at the provider edge.
_OWNED_HEADERS = _HOP_BY_HOP | {"authorization", "host", "content-length"}
_SINGLETON_HEADERS = frozenset({"content-length", "authorization", "host"})

_ERROR_STATUS = {
    "relay_token_invalid": 401,
    "relay_not_armed": 401,
    "relay_nonce_mismatch": 401,
    "relay_nonce_invalid": 401,
    "relay_credential_invalid": 401,
    "relay_endpoint_not_allowed": 403,
    "relay_allowlist_empty": 403,
    "relay_endpoint_invalid": 403,
    "relay_request_invalid": 400,
    "relay_encoding_unsupported": 501,
    "relay_head_too_large": 431,
    "relay_body_too_large": 413,
    "relay_upstream_unavailable": 502,
}
_ERROR_REASON = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    413: "Content Too Large",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    501: "Not Implemented",
    502: "Bad Gateway",
}

_CONFIG_KEYS = frozenset(
    {"socket_path", "endpoint", "allowed_endpoints", "max_body_bytes", "nonce", "credential"}
)

# A connector opens one upstream connection for one request. The seam exists
# so hermetic tests reach a fake provider over plain HTTP; the default
# connector dials the allowlisted HTTPS endpoint.
Connector = Callable[[str, float, float], http.client.HTTPConnection]


class _RequestError(Exception):
    """Report one fail-closed request failure by stable, credential-free code."""

    def __init__(self, code: str) -> None:
        """Store the stable relay code."""
        super().__init__(code)
        self.code = code


class _ParsedRequest(NamedTuple):
    """One validated request head ready for relay."""

    method: str
    target: str
    headers: dict[str, str]
    content_length: int


def _https_connector(
    url: str, connect_timeout: float, read_timeout: float
) -> http.client.HTTPConnection:
    """Open one connected HTTPS connection to the endpoint."""
    parts = urlsplit(url)
    host = parts.hostname
    if host is None:
        # The policy regex rejects an endpoint without a host; keep the type
        # honest and fail closed if one ever reaches the connector.
        raise RelayError("relay_endpoint_invalid")
    connection = http.client.HTTPSConnection(host, parts.port, timeout=connect_timeout)
    connection.connect()
    if connection.sock is not None:
        connection.sock.settimeout(read_timeout)
    return connection


def _require_socket_path(socket_path: str) -> None:
    """Validate the host socket path at the construction boundary."""
    if (
        not isinstance(socket_path, str)
        or not socket_path.startswith("/")
        or len(socket_path.encode("utf-8")) > _MAX_SOCKET_PATH_BYTES
    ):
        raise RelayError("relay_socket_path_invalid")


class RelayServer:
    """Serve one nonce-bound unix socket that relays allowlisted HTTPS requests.

    The server holds one armed credential for one run. Every guest request
    must present the run token; the credential is released only for the
    armed nonce and the pinned endpoint. The socket file is owner-only and
    is removed on close.

    Lifecycle: ``bind`` creates and listens on the socket file, ``serve``
    runs the accept loop until ``stop`` is called from another thread, and
    ``close`` stops serving, unlinks the socket file, and removes the
    credential from memory. ``close`` is idempotent and the server is a
    context manager.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        policy: RelayPolicy,
        nonce: str,
        credential: str,
        socket_path: str,
        connector: Connector | None = None,
        request_timeout: float = _REQUEST_TIMEOUT,
        connect_timeout: float = _CONNECT_TIMEOUT,
        read_timeout: float = _READ_TIMEOUT,
    ) -> None:
        """Validate the binding, arm the credential, and prepare the listener."""
        _require_socket_path(socket_path)
        if endpoint not in policy.allowed_endpoints:
            raise RelayError("relay_endpoint_not_allowed")
        for timeout in (request_timeout, connect_timeout, read_timeout):
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise RelayError("relay_timeout_invalid")
        self._endpoint = endpoint
        self._policy = policy
        self._socket_path = socket_path
        self._connector = connector or _https_connector
        self._request_timeout = float(request_timeout)
        self._connect_timeout = float(connect_timeout)
        self._read_timeout = float(read_timeout)
        self._relay = ProviderRelay(policy)
        self._relay.arm(nonce, credential)
        self._server: _RelayUnixServer | None = None
        self._serving = False
        self._stop_requested = False
        self._closed = False

    def bind(self) -> None:
        """Create the socket file and start listening on it."""
        if os.path.lexists(self._socket_path):
            if not stat.S_ISSOCK(os.lstat(self._socket_path).st_mode):
                raise RelayError("relay_socket_path_invalid")
            os.unlink(self._socket_path)
        try:
            self._server = _RelayUnixServer(self._socket_path, _GuestHandler)
            self._server.relay = self
            # Owner-only: the worker user and root-mapped guests can connect;
            # other local users cannot reach the armed credential.
            os.chmod(self._socket_path, 0o600)
        except OSError as exc:
            raise RelayError("relay_socket_bind_failed") from exc

    def serve(self) -> None:
        """Run the accept loop until ``stop`` is requested from another thread."""
        if self._stop_requested or self._closed:
            return
        server = self._server
        if server is None:
            raise RelayError("relay_not_bound")
        self._serving = True
        try:
            server.serve_forever(poll_interval=_POLL_INTERVAL)
        finally:
            self._serving = False

    def stop(self) -> None:
        """Request the accept loop to finish; safe from any thread."""
        self._stop_requested = True
        if self._serving and self._server is not None:
            self._server.shutdown()

    def close(self) -> None:
        """Stop serving, remove the socket file, and wipe the credential."""
        if self._closed:
            return
        self._closed = True
        self.stop()
        if self._server is not None:
            self._server.server_close()
            self._server = None
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._socket_path)
        self._relay.close()

    def __enter__(self) -> Self:
        """Enter the guarded operation."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Remove the credential and the socket file on any exit path."""
        self.close()

    def _credential_for(self, token: str) -> str:
        """Release the credential for one run token, or raise the relay code."""
        try:
            return cast(str, self._relay.token_for(self._endpoint, token))
        except RelayError as exc:
            raise _RequestError(exc.code) from exc


class _RelayUnixServer(socketserver.ThreadingUnixStreamServer):
    """Threaded unix-stream server carrying the relay binding."""

    daemon_threads = True
    relay: RelayServer

    def handle_error(self, request: object, client_address: object) -> None:
        """Report one connection failure and keep serving.

        A single guest connection failing must not stop the relay. The
        report carries the exception type and message only; it never
        carries a credential or a request body.
        """
        exc_type, exc, _ = sys.exc_info()
        name = exc_type.__name__ if exc_type is not None else "Exception"
        sys.stderr.write(f"relay_server: connection error: {name}: {exc}\n")


class _GuestHandler(socketserver.BaseRequestHandler):
    """Handle one guest connection; all relay policy lives in module functions."""

    def handle(self) -> None:
        """Serve one request from the guest forwarder."""
        server = self.server
        if isinstance(server, _RelayUnixServer):
            _serve_connection(self.request, server.relay)


def _serve_connection(conn: socket.socket, relay: RelayServer) -> None:
    """Read one request, relay it, and write the response or an error."""
    conn.settimeout(relay._request_timeout)
    try:
        head, rest = _read_head(conn)
        request = _parse_request(head)
        credential = relay._credential_for(_token_from_headers(request.headers))
        if request.content_length > relay._policy.max_body_bytes:
            raise _RequestError("relay_body_too_large")
        body = _read_body(conn, request, rest)
        _forward(conn, relay, request, body, credential)
    except _RequestError as exc:
        _write_error(conn, exc.code)
    except (OSError, http.client.HTTPException):
        # The guest vanished, a bounded wait expired, or the provider body
        # truncated. The response head may already be with the guest, so the
        # connection closes without a second report.
        pass
    finally:
        with contextlib.suppress(OSError):
            conn.close()


def _read_head(conn: socket.socket) -> tuple[bytes, bytes]:
    """Read the request head, returning the head bytes and the buffered rest."""
    buf = bytearray()
    while True:
        index = buf.find(b"\r\n\r\n")
        if index != -1:
            return bytes(buf[: index + 4]), bytes(buf[index + 4 :])
        chunk = conn.recv(_CHUNK)
        if not chunk:
            raise _RequestError("relay_request_invalid")
        buf += chunk
        if len(buf) > _MAX_HEAD_BYTES:
            raise _RequestError("relay_head_too_large")


def _parse_request(head: bytes) -> _ParsedRequest:
    """Parse and validate the request head; raise one fail-closed code."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        raise _RequestError("relay_request_invalid") from None
    lines = text.split("\r\n")
    request_line = lines[0].split(" ")
    if len(request_line) != 3:
        raise _RequestError("relay_request_invalid")
    method, target, version = request_line
    if method not in _METHODS or version not in _VERSIONS:
        raise _RequestError("relay_request_invalid")
    if not _target_ok(target):
        raise _RequestError("relay_request_invalid")
    headers: dict[str, str] = {}
    content_length = 0
    for line in lines[1:]:
        if line:
            _parse_header(headers, line)
    if "transfer-encoding" in headers:
        raise _RequestError("relay_encoding_unsupported")
    if "content-length" in headers:
        raw_length = headers["content-length"]
        if _CONTENT_LENGTH_RE.fullmatch(raw_length) is None:
            raise _RequestError("relay_request_invalid")
        content_length = int(raw_length)
    return _ParsedRequest(method, target, headers, content_length)


def _parse_header(headers: dict[str, str], line: str) -> None:
    """Add one validated header line to the parsed header map."""
    name, separator, value = line.partition(":")
    if not separator or _HEADER_NAME_RE.fullmatch(name) is None:
        raise _RequestError("relay_request_invalid")
    # Strip the optional whitespace around a field value (RFC 9110 OWS);
    # interior spaces are part of the value.
    value = value.strip(" \t")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise _RequestError("relay_request_invalid")
    key = name.lower()
    if key in _SINGLETON_HEADERS and key in headers:
        raise _RequestError("relay_request_invalid")
    headers.setdefault(key, value)


def _target_ok(target: str) -> bool:
    """Return whether the request target is a safe single-endpoint path."""
    if len(target.encode("utf-8")) > _MAX_TARGET_BYTES:
        return False
    if _TARGET_RE.fullmatch(target) is None or target.startswith("//"):
        return False
    return ".." not in target.split("/")


def _token_from_headers(headers: dict[str, str]) -> str:
    """Return the run token from the Authorization header, or raise 401."""
    value = headers.get("authorization")
    if value is None:
        raise _RequestError("relay_token_invalid")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise _RequestError("relay_token_invalid")
    return token


def _read_body(conn: socket.socket, request: _ParsedRequest, rest: bytes) -> bytes:
    """Read exactly the declared body within the policy limit."""
    if request.content_length < len(rest):
        raise _RequestError("relay_request_invalid")
    chunks = [rest[: request.content_length]]
    missing = request.content_length - len(chunks[0])
    while missing > 0:
        chunk = conn.recv(min(_CHUNK, missing))
        if not chunk:
            raise _RequestError("relay_request_invalid")
        chunks.append(chunk)
        missing -= len(chunk)
    return b"".join(chunks)


def _write_error(conn: socket.socket, code: str) -> None:
    """Write one credential-free error response with the stable code."""
    status = _ERROR_STATUS.get(code, 500)
    payload = json.dumps({"code": code}).encode()
    head = (
        f"HTTP/1.1 {status} {_ERROR_REASON.get(status, 'Internal Server Error')}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    # The guest may be gone; the error report has nowhere to go then.
    with contextlib.suppress(OSError):
        conn.sendall(head + payload)


def _forward(
    conn: socket.socket,
    relay: RelayServer,
    request: _ParsedRequest,
    body: bytes,
    credential: str,
) -> None:
    """Send one request to the allowlisted endpoint and stream the response."""
    parts = urlsplit(relay._endpoint)
    selector = (parts.path or "") + request.target
    headers = {name: value for name, value in request.headers.items() if name not in _OWNED_HEADERS}
    headers["host"] = parts.netloc
    headers["authorization"] = f"Bearer {credential}"
    connection = relay._connector(relay._endpoint, relay._connect_timeout, relay._read_timeout)
    try:
        connection.request(request.method, selector, body=body or None, headers=headers)
        response = connection.getresponse()
    except (OSError, http.client.HTTPException) as exc:
        _close_quietly(connection)
        raise _RequestError("relay_upstream_unavailable") from exc
    try:
        _write_response(conn, response)
    finally:
        _close_quietly(response)
        _close_quietly(connection)


def _write_response(conn: socket.socket, response: http.client.HTTPResponse) -> None:
    """Write the upstream status, headers, and body to the guest connection."""
    reason = response.reason
    if not isinstance(reason, str) or _REASON_RE.fullmatch(reason) is None or not reason:
        reason = "OK"
    content_length: int | None = None
    head_lines = [f"HTTP/1.1 {response.status} {reason}"]
    for name, value in response.getheaders():
        key = name.lower()
        if key in _HOP_BY_HOP:
            continue
        if key == "content-length":
            if _CONTENT_LENGTH_RE.fullmatch(value) is None:
                raise _RequestError("relay_upstream_unavailable")
            content_length = int(value)
        head_lines.append(f"{name}: {value}")
    if content_length is None:
        # Re-frame unknown-length bodies so the guest sees bounded, verifiable
        # chunks instead of a close-delimited stream.
        head_lines.append("Transfer-Encoding: chunked")
    head_lines.append("Connection: close")
    conn.sendall(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1"))
    if content_length is not None:
        remaining = content_length
        while remaining > 0:
            chunk = response.read(min(_CHUNK, remaining))
            if not chunk:
                break
            conn.sendall(chunk)
            remaining -= len(chunk)
        return
    while True:
        chunk = response.read(_CHUNK)
        if not chunk:
            break
        conn.sendall(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
    conn.sendall(b"0\r\n\r\n")


def _close_quietly(target: object) -> None:
    """Close one connection object and ignore a closed-already state."""
    with contextlib.suppress(OSError):
        target.close()  # type: ignore[attr-defined]


def _read_config() -> dict[str, object]:
    """Read and shape-check the stdin configuration document."""
    raw = sys.stdin.buffer.read(_MAX_CONFIG_BYTES + 1)
    if len(raw) > _MAX_CONFIG_BYTES:
        raise RelayError("relay_config_invalid")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RelayError("relay_config_invalid") from None
    if not isinstance(document, dict) or set(document) != _CONFIG_KEYS:
        raise RelayError("relay_config_invalid")
    return document


def _build_server(document: dict[str, object]) -> RelayServer:
    """Build one relay server from the validated configuration document."""
    endpoints = document["allowed_endpoints"]
    if not isinstance(endpoints, list) or any(not isinstance(item, str) for item in endpoints):
        raise RelayError("relay_config_invalid")
    for key in ("socket_path", "endpoint", "nonce", "credential"):
        if not isinstance(document[key], str):
            raise RelayError("relay_config_invalid")
    max_body_bytes = document["max_body_bytes"]
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
        raise RelayError("relay_config_invalid")
    return RelayServer(
        endpoint=document["endpoint"],  # type: ignore[arg-type]
        policy=RelayPolicy(
            allowed_endpoints=tuple(endpoints),
            max_body_bytes=max_body_bytes,
        ),
        nonce=document["nonce"],  # type: ignore[arg-type]
        credential=document["credential"],  # type: ignore[arg-type]
        socket_path=document["socket_path"],  # type: ignore[arg-type]
    )


def _watch_stop(stop: threading.Event, server: RelayServer) -> None:
    """Wait for the stop request and ask the accept loop to finish."""
    stop.wait()
    server.stop()


def main() -> int:
    """Run one relay server process. Return 0 on clean stop, 2 on config error."""
    try:
        server = _build_server(_read_config())
    except RelayError as exc:
        sys.stderr.write(f"relay_server: {exc.code}\n")
        return 2
    stop = threading.Event()

    def request_stop(*_: object) -> None:
        """Record the termination request; the watcher thread stops the loop."""
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    with server:
        try:
            server.bind()
        except RelayError as exc:
            sys.stderr.write(f"relay_server: {exc.code}\n")
            return 2
        watcher = threading.Thread(target=_watch_stop, args=(stop, server), daemon=True)
        watcher.start()
        sys.stdout.write("ready\n")
        sys.stdout.flush()
        server.serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
