"""Behavior tests for the host-side relay server (Hephaestus #3923 increment 2).

The server listens on a nonce-bound unix socket, holds the per-run provider
credential, and forwards allowlisted HTTPS requests with the credential.
Tests drive the real listener over real unix sockets and reach a fake
provider through the connector seam.
"""

from __future__ import annotations

import http.client
import http.server
import json
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from agent_isolation_adapter.relay import RelayError, RelayPolicy
from agent_isolation_adapter.relay_server import RelayServer

_ENDPOINT = "https://provider.example.invalid"
_OTHER = "https://attacker.example.invalid"
_NONCE = "a" * 32
_OTHER_NONCE = "b" * 32
_CREDENTIAL = "not-a-real-credential"
_MAX_BODY = 4096


class _ProviderHandler(http.server.BaseHTTPRequestHandler):
    """A minimal provider that records requests and echoes them back."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.received.append(  # type: ignore[attr-defined]
            {
                "method": method,
                "path": self.path,
                "host": self.headers.get("Host"),
                "authorization": self.headers.get("Authorization"),
                "body": body,
                "proxy_authorization": self.headers.get("Proxy-Authorization"),
                "expect": self.headers.get("Expect"),
                "x_test": self.headers.get("X-Test"),
            }
        )
        if self.path == "/truncated":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"x" * 10)
            self.wfile.flush()
            # Close before the declared body completes: the provider truncates.
            self.close_connection = True
            return
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in (b"data: one\n\n", b"data: two\n\n", b"data: three\n\n"):
                self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        payload = json.dumps(
            {"method": method, "path": self.path, "body": body.decode("utf-8", "replace")}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        """Keep the test output clean."""


class _Provider(http.server.ThreadingHTTPServer):
    daemon_threads = True
    received: list[dict[str, object]]


@pytest.fixture
def provider() -> Iterator[tuple[_Provider, threading.Thread, int]]:
    """Run a fake provider on a loopback port and yield its handle."""
    server = _Provider(("127.0.0.1", 0), _ProviderHandler)
    server.received = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, thread, int(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def socket_dir() -> Iterator[str]:
    """Provide a short-lived directory for unix socket paths."""
    path = tempfile.mkdtemp(prefix="heph-relay-")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _make_server(
    socket_path: str,
    provider_port: int,
    *,
    endpoint: str = _ENDPOINT,
    allowed_endpoints: tuple[str, ...] = (_ENDPOINT,),
    max_body_bytes: int = _MAX_BODY,
) -> RelayServer:
    """Build a relay server whose connector reaches the fake provider."""

    def connector(
        url: str, connect_timeout: float, read_timeout: float
    ) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", provider_port, timeout=connect_timeout)

    return RelayServer(
        endpoint=endpoint,
        policy=RelayPolicy(allowed_endpoints=allowed_endpoints, max_body_bytes=max_body_bytes),
        nonce=_NONCE,
        credential=_CREDENTIAL,
        socket_path=socket_path,
        connector=connector,
        request_timeout=5.0,
        connect_timeout=2.0,
        read_timeout=5.0,
    )


@pytest.fixture
def running_server(
    socket_dir: str, provider: tuple[_Provider, threading.Thread, int]
) -> Iterator[tuple[RelayServer, Path]]:
    """Bind, serve, and tear down one relay server on a real unix socket."""
    socket_path = Path(socket_dir) / "relay.sock"
    server = _make_server(str(socket_path), provider[2])
    server.bind()
    serve_thread = threading.Thread(target=server.serve, daemon=True)
    serve_thread.start()
    try:
        yield server, socket_path
    finally:
        server.stop()
        server.close()
        serve_thread.join(timeout=5)


def _raw_request(
    method: str = "POST",
    target: str = "/v1/responses",
    *,
    token: str | None = _NONCE,
    body: bytes = b"",
    extra_headers: tuple[tuple[str, str], ...] = (),
    raw: bytes | None = None,
) -> bytes:
    """Build one raw HTTP/1.1 request for the unix socket client."""
    if raw is not None:
        return raw
    lines = [f"{method} {target} HTTP/1.1"]
    if token is not None:
        lines.append(f"Authorization: Bearer {token}")
    lines.append(f"Content-Length: {len(body)}")
    for name, value in extra_headers:
        lines.append(f"{name}: {value}")
    head = "\r\n".join(lines).encode() + b"\r\n\r\n"
    return head + body


def _parse_response(data: bytes) -> tuple[int, dict[str, str], bytes]:
    """Parse one HTTP response written by the relay server."""
    head, _, body = data.partition(b"\r\n\r\n")
    status_line, _, header_block = head.partition(b"\r\n")
    status = int(status_line.split(b" ")[1])
    headers = {}
    for line in header_block.split(b"\r\n"):
        name, _, value = line.partition(b": ")
        headers[name.decode().lower()] = value.decode()
    if headers.get("transfer-encoding") == "chunked":
        body = _decode_chunked(body)
    elif "content-length" in headers:
        body = body[: int(headers["content-length"])]
    return status, headers, body


def _decode_chunked(body: bytes) -> bytes:
    """Decode a chunked transfer body."""
    out = bytearray()
    index = 0
    while True:
        end = body.index(b"\r\n", index)
        size = int(body[index:end], 16)
        if size == 0:
            break
        start = end + 2
        out += body[start : start + size]
        index = start + size + 2
    return bytes(out)


def _unix_exchange(socket_path: Path, raw: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send one raw request over the relay socket and read the response."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5.0)
        sock.connect(str(socket_path))
        try:
            sock.sendall(raw)
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            # The relay may close early when it rejects a head or body over a
            # limit. The rejection response is already buffered for reading.
            pass
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return _parse_response(data)


def test_server_forwards_request_with_relay_credential(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
) -> None:
    """A correctly tokened request reaches the provider with the credential."""
    _, socket_path = running_server
    status, _, body = _unix_exchange(
        socket_path, _raw_request(body=json.dumps({"prompt": "hi"}).encode())
    )
    assert status == 200
    record = provider[0].received[0]
    assert record["method"] == "POST"
    assert record["path"] == "/v1/responses"
    assert record["body"] == json.dumps({"prompt": "hi"}).encode()
    assert record["authorization"] == f"Bearer {_CREDENTIAL}"
    assert record["host"] == "provider.example.invalid"
    assert _NONCE not in body.decode()
    assert json.loads(body)["path"] == "/v1/responses"


@pytest.mark.parametrize(
    ("extra_headers", "expected_code"),
    [
        ((), "relay_token_invalid"),
        ((("Authorization", "Bearer " + _OTHER_NONCE),), "relay_nonce_mismatch"),
        ((("Authorization", _NONCE),), "relay_token_invalid"),
    ],
    ids=("missing", "wrong-nonce", "no-scheme"),
)
def test_server_rejects_bad_token_before_reaching_provider(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
    extra_headers: tuple[str, str],
    expected_code: str,
) -> None:
    """A bad or missing token fails closed and never reaches the provider."""
    _, socket_path = running_server
    raw = _raw_request(token=None, extra_headers=extra_headers)
    status, _, body = _unix_exchange(socket_path, raw)
    assert status == 401
    assert json.loads(body)["code"] == expected_code
    assert provider[0].received == []


@pytest.mark.parametrize(
    ("body_size", "expected_status", "expected_code"),
    [(_MAX_BODY, 200, None), (_MAX_BODY + 1, 413, "relay_body_too_large")],
    ids=("at-limit", "over-limit"),
)
def test_server_enforces_body_limit(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
    body_size: int,
    expected_status: int,
    expected_code: str | None,
) -> None:
    """The body limit accepts the limit and rejects one byte over it."""
    _, socket_path = running_server
    status, _, body = _unix_exchange(socket_path, _raw_request(body=b"x" * body_size))
    assert status == expected_status
    if expected_code is not None:
        assert json.loads(body)["code"] == expected_code
    if expected_status != 200:
        assert provider[0].received == []


@pytest.mark.parametrize(
    "raw",
    [
        b"GARBAGE\r\n\r\n",
        b"GET /x HTT/1.1\r\n\r\n",
        b"get /x HTTP/1.1\r\n\r\n",
        b"CONNECT /x HTTP/1.1\r\n\r\n",
        b"POST //provider.example.invalid/x HTTP/1.1\r\n\r\n",
        b"POST /x?query=1 HTTP/1.1\r\n\r\n",
        b"POST /x y HTTP/1.1\r\n\r\n",
        b"POST /../etc/passwd HTTP/1.1\r\n\r\n",
        b"POST /x HTTP/1.1\r\nBad-Header\r\n\r\n",
    ],
    ids=(
        "garbage",
        "bad-version",
        "lowercase-method",
        "connect-method",
        "scheme-prefixed-target",
        "query-target",
        "space-in-target",
        "parent-segment",
        "header-without-colon",
    ),
)
def test_server_rejects_malformed_requests(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
    raw: bytes,
) -> None:
    """A malformed request fails closed with 400 and never reaches the provider."""
    _, socket_path = running_server
    status, _, body = _unix_exchange(socket_path, raw)
    assert status == 400
    assert json.loads(body)["code"] == "relay_request_invalid"
    assert provider[0].received == []


def test_server_rejects_chunked_request_body(
    running_server: tuple[RelayServer, Path],
) -> None:
    """A chunked request body is refused because the server reads bounded sizes."""
    _, socket_path = running_server
    raw = (
        b"POST /v1/responses HTTP/1.1\r\n"
        + f"Authorization: Bearer {_NONCE}\r\n".encode()
        + b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
    )
    status, _, body = _unix_exchange(socket_path, raw)
    assert status == 501
    assert json.loads(body)["code"] == "relay_encoding_unsupported"


def test_server_rejects_oversized_request_head(running_server: tuple[RelayServer, Path]) -> None:
    """A request head over the cap is refused with 431."""
    _, socket_path = running_server
    filler = b"X-Pad: " + b"z" * 1024 + b"\r\n"
    raw = (
        b"POST /v1/responses HTTP/1.1\r\n"
        + f"Authorization: Bearer {_NONCE}\r\n".encode()
        + filler * 80
        + b"\r\n"
    )
    status, _, body = _unix_exchange(socket_path, raw)
    assert status == 431
    assert json.loads(body)["code"] == "relay_head_too_large"


def test_server_streams_provider_response(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
) -> None:
    """A chunked provider response streams through to the guest in order."""
    _, socket_path = running_server
    status, headers, body = _unix_exchange(socket_path, _raw_request(target="/stream"))
    assert status == 200
    assert headers["content-type"] == "text/event-stream"
    assert body == b"data: one\n\ndata: two\n\ndata: three\n\n"
    assert provider[0].received[0]["path"] == "/stream"


def test_server_strips_hop_by_hop_headers(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
) -> None:
    """Hop-by-hop and credential headers never cross to the provider."""
    _, socket_path = running_server
    status, _, _ = _unix_exchange(
        socket_path,
        _raw_request(
            extra_headers=(
                ("Proxy-Authorization", "Bearer guest-secret"),
                ("Connection", "keep-alive"),
                ("Expect", "100-continue"),
                ("X-Test", "kept"),
            )
        ),
    )
    assert status == 200
    record = provider[0].received[0]
    assert record["proxy_authorization"] is None
    assert record["expect"] is None
    assert record["x_test"] == "kept"


def test_server_returns_upstream_unavailable_when_provider_is_down(
    socket_dir: str,
) -> None:
    """A refused upstream connection becomes a credential-free 502."""
    # Reserve a port, then close the listener so the connection is refused.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = int(probe.getsockname()[1])
    probe.close()
    server = _make_server(str(Path(socket_dir) / "relay.sock"), dead_port)
    server.bind()
    serve_thread = threading.Thread(target=server.serve, daemon=True)
    serve_thread.start()
    try:
        status, _, body = _unix_exchange(Path(socket_dir) / "relay.sock", _raw_request(body=b"{}"))
        assert status == 502
        assert json.loads(body)["code"] == "relay_upstream_unavailable"
    finally:
        server.stop()
        server.close()
        serve_thread.join(timeout=5)


def test_server_serves_concurrent_requests(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
) -> None:
    """Two simultaneous guest requests are both forwarded and answered."""
    _, socket_path = running_server
    results: list[int] = []

    def exchange() -> None:
        status, _, _ = _unix_exchange(socket_path, _raw_request(body=b"{}"))
        results.append(status)

    threads = [threading.Thread(target=exchange) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(results) == [200, 200]
    assert len(provider[0].received) == 2


def test_server_survives_a_truncated_provider_body(
    running_server: tuple[RelayServer, Path],
    provider: tuple[_Provider, threading.Thread, int],
) -> None:
    """A provider that closes mid-body truncates the response; the relay keeps serving."""
    _, socket_path = running_server
    status, _, body = _unix_exchange(socket_path, _raw_request(target="/truncated"))
    assert status == 200
    assert body == b"x" * 10
    status, _, body = _unix_exchange(socket_path, _raw_request(body=b"{}"))
    assert status == 200
    assert json.loads(body)["path"] == "/v1/responses"


def test_bind_replaces_a_stale_socket_file(
    socket_dir: str, provider: tuple[_Provider, threading.Thread, int]
) -> None:
    """A socket file left by a crashed run is replaced on bind."""
    socket_path = Path(socket_dir) / "relay.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(socket_path))
    stale.close()
    server = _make_server(str(socket_path), provider[2])
    server.bind()
    serve_thread = threading.Thread(target=server.serve, daemon=True)
    serve_thread.start()
    try:
        status, _, _ = _unix_exchange(socket_path, _raw_request(body=b"{}"))
        assert status == 200
    finally:
        server.stop()
        server.close()
        serve_thread.join(timeout=5)


def test_bind_refuses_a_non_socket_file(socket_dir: str) -> None:
    """A regular file at the socket path is refused, not replaced."""
    socket_path = Path(socket_dir) / "relay.sock"
    socket_path.write_bytes(b"not a socket")
    server = _make_server(str(socket_path), 1)
    with pytest.raises(RelayError) as excinfo:
        server.bind()
    assert excinfo.value.code == "relay_socket_path_invalid"
    assert socket_path.read_bytes() == b"not a socket"


@pytest.mark.parametrize(
    ("socket_path", "endpoint", "allowed", "expected_code"),
    [
        ("relative.sock", _ENDPOINT, (_ENDPOINT,), "relay_socket_path_invalid"),
        ("/" + "s" * 200, _ENDPOINT, (_ENDPOINT,), "relay_socket_path_invalid"),
        ("/valid/path.sock", _OTHER, (_ENDPOINT,), "relay_endpoint_not_allowed"),
        ("/valid/path.sock", _ENDPOINT, (_OTHER,), "relay_endpoint_not_allowed"),
    ],
    ids=("relative-path", "long-path", "endpoint-not-allowed", "allowlist-miss"),
)
def test_server_construction_rejects_bad_bindings(
    socket_dir: str,
    socket_path: str,
    endpoint: str,
    allowed: tuple[str, ...],
    expected_code: str,
) -> None:
    """Construction validates the socket path and the endpoint allowlist binding."""
    with pytest.raises(RelayError) as excinfo:
        RelayServer(
            endpoint=endpoint,
            policy=RelayPolicy(allowed_endpoints=allowed, max_body_bytes=_MAX_BODY),
            nonce=_NONCE,
            credential=_CREDENTIAL,
            socket_path=socket_path,
        )
    assert excinfo.value.code == expected_code


def test_server_close_removes_socket_and_stops_serving(
    socket_dir: str, provider: tuple[_Provider, threading.Thread, int]
) -> None:
    """Close removes the socket file and refuses new connections."""
    socket_path = Path(socket_dir) / "relay.sock"
    server = _make_server(str(socket_path), provider[2])
    server.bind()
    serve_thread = threading.Thread(target=server.serve, daemon=True)
    serve_thread.start()
    server.stop()
    server.close()
    serve_thread.join(timeout=5)
    assert not socket_path.exists()
    with pytest.raises(OSError):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(str(socket_path))


def _config_document(socket_path: str) -> bytes:
    """Build one valid stdin configuration document for the CLI."""
    return json.dumps(
        {
            "socket_path": socket_path,
            "endpoint": _ENDPOINT,
            "allowed_endpoints": [_ENDPOINT],
            "max_body_bytes": _MAX_BODY,
            "nonce": _NONCE,
            "credential": _CREDENTIAL,
        }
    ).encode()


def _run_cli(document: bytes, socket_path: str) -> tuple[int, bytes, bytes]:
    """Run the relay server CLI and return its exit code and captured streams."""
    process = subprocess.Popen(
        [sys.executable, "-m", "agent_isolation_adapter.relay_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(document)
    process.stdin.close()
    ready = process.stdout.readline()
    process.send_signal(signal.SIGTERM)
    stdout_rest, stderr = process.communicate(timeout=10)
    code = int(process.returncode)
    assert ready == b"ready\n", f"CLI did not report readiness: {ready!r}"
    return code, ready + stdout_rest, stderr


def test_cli_reports_ready_and_shuts_down_cleanly(socket_dir: str) -> None:
    """The CLI reports readiness, stops on SIGTERM, and leaves no socket."""
    socket_path = str(Path(socket_dir) / "relay.sock")
    code, out, err = _run_cli(_config_document(socket_path), socket_path)
    assert code == 0
    assert _CREDENTIAL.encode() not in out + err
    assert not Path(socket_path).exists()


def test_cli_rejects_bad_config_without_leaking_credential(socket_dir: str) -> None:
    """A malformed configuration document fails with a stable code and no secret."""
    document = json.dumps({"socket_path": str(Path(socket_dir) / "relay.sock")}).encode()
    process = subprocess.Popen(
        [sys.executable, "-m", "agent_isolation_adapter.relay_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None
    process.stdin.write(document)
    process.stdin.close()
    out, err = process.communicate(timeout=10)
    assert process.returncode == 2
    assert b"relay_config_invalid" in err
    assert _CREDENTIAL.encode() not in out + err
