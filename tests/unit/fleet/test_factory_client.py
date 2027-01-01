"""Exercise the bounded Agamemnon factory client and its HTTP transport."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from hephaestus.fleet.factory_client import (
    AgamemnonFactoryClient,
    FactoryClientError,
    json_http_transport,
)

pytestmark = pytest.mark.precommit

_HEAD = "c" * 40


class RecordingTransport:
    """Capture every request and return queued responses."""

    def __init__(self, responses: list[tuple[int, object]] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []
        self.responses = responses or [(200, {"ok": True})]

    def __call__(
        self, method: str, path: str, body: dict[str, object] | None
    ) -> tuple[int, object]:
        self.calls.append((method, path, body))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def client_with(
    responses: list[tuple[int, object]] | None = None,
) -> tuple[AgamemnonFactoryClient, RecordingTransport]:
    """Build a client backed by a recording transport."""
    transport = RecordingTransport(responses)
    return AgamemnonFactoryClient("http://agamemnon.test", "token", transport=transport), transport


def test_get_task_quotes_task_id_in_path() -> None:
    """Task identifiers are quoted before they enter the URL path."""
    client, transport = client_with([(200, {"id": "task/1"})])
    assert client.get_task("task/1") == {"id": "task/1"}
    assert transport.calls == [("GET", "/v1/factory/tasks/task%2F1", None)]


def test_claim_posts_generation_identity_and_lease() -> None:
    """Claim sends the exact fenced lease identity payload."""
    client, transport = client_with()
    client.claim(
        "task-1",
        generation=3,
        role="implementation",
        agent_id="worker-1-implementation",
        worker_id="worker-1",
        session_id="session-1",
        lease_seconds=120,
    )
    method, path, body = transport.calls[0]
    assert (method, path) == ("POST", "/v1/factory/tasks/task-1/claim")
    assert body == {
        "generation": 3,
        "role": "implementation",
        "agentId": "worker-1-implementation",
        "workerId": "worker-1",
        "sessionId": "session-1",
        "leaseSeconds": 120,
    }


def test_heartbeat_and_release_post_lease_identity() -> None:
    """Heartbeat and release renew or clear the same lease identity."""
    client, transport = client_with()
    client.heartbeat("task-1", generation=3, lease_id="lease-1", worker_id="worker-1")
    client.release(
        "task-1",
        generation=3,
        lease_id="lease-1",
        worker_id="worker-1",
        reason="agent_failed",
    )
    assert transport.calls == [
        (
            "POST",
            "/v1/factory/tasks/task-1/heartbeat",
            {"generation": 3, "leaseId": "lease-1", "workerId": "worker-1"},
        ),
        (
            "POST",
            "/v1/factory/tasks/task-1/release",
            {
                "generation": 3,
                "leaseId": "lease-1",
                "workerId": "worker-1",
                "reason": "agent_failed",
            },
        ),
    ]


def test_record_artifact_posts_kind_and_digest() -> None:
    """Artifact recording binds the role kind and value to the lease."""
    client, transport = client_with()
    client.record_artifact(
        "task-1",
        generation=2,
        lease_id="lease-1",
        worker_id="worker-1",
        artifact_kind="plan-digest",
        artifact="sha256:" + "d" * 64,
    )
    assert transport.calls[0][2] == {
        "generation": 2,
        "leaseId": "lease-1",
        "workerId": "worker-1",
        "artifactKind": "plan-digest",
        "artifact": "sha256:" + "d" * 64,
    }


def test_record_artifact_posts_pr_number_when_present() -> None:
    """PR-head artifacts carry their pull request number for replay fencing."""
    client, transport = client_with()
    client.record_artifact(
        "task-1",
        generation=2,
        lease_id="lease-1",
        worker_id="worker-1",
        artifact_kind="pr-head",
        artifact=_HEAD,
        pr_number=7,
    )
    assert transport.calls[0][2] == {
        "generation": 2,
        "leaseId": "lease-1",
        "workerId": "worker-1",
        "artifactKind": "pr-head",
        "artifact": _HEAD,
        "prNumber": 7,
    }


def test_record_verdict_includes_required_lease_fields_and_optional_findings() -> None:
    """Verdict requests always carry generation and lease identity."""
    client, transport = client_with()
    client.record_verdict(
        "task-1",
        generation=2,
        lease_id="lease-1",
        worker_id="worker-1",
        verdict_id="verdict-1",
        kind="plan-no-go",
        artifact="sha256:" + "d" * 64,
        reviewer="worker-1:review",
        author="worker-1:stage",
        findings_ref="https://github.com/o/r/issues/4#issuecomment-1",
        findings={"summary": "missing rollback"},
    )
    assert transport.calls[0][2] == {
        "generation": 2,
        "leaseId": "lease-1",
        "workerId": "worker-1",
        "verdictId": "verdict-1",
        "kind": "plan-no-go",
        "artifact": "sha256:" + "d" * 64,
        "reviewer": "worker-1:review",
        "author": "worker-1:stage",
        "findingsRef": "https://github.com/o/r/issues/4#issuecomment-1",
        "findings": {"summary": "missing rollback"},
    }


def test_record_verdict_omits_absent_optional_fields() -> None:
    """A clean go verdict omits findings fields."""
    client, transport = client_with()
    client.record_verdict(
        "task-1",
        generation=2,
        lease_id="lease-1",
        worker_id="worker-1",
        verdict_id="verdict-2",
        kind="plan-go",
        artifact="sha256:" + "d" * 64,
        reviewer="reviewer",
        author="author",
    )
    body = transport.calls[0][2]
    assert body is not None
    assert "findingsRef" not in body
    assert "findings" not in body


def test_ask_clarification_posts_scoped_question() -> None:
    """Clarification requests send the question, options, and scope revision."""
    client, transport = client_with()
    client.ask_clarification(
        "task-1",
        generation=2,
        lease_id="lease-1",
        worker_id="worker-1",
        question_id="Q-1",
        scope_revision="revision-1",
        question="Which database?",
        options=("Postgres", "SQLite"),
    )
    assert transport.calls[0] == (
        "POST",
        "/v1/factory/tasks/task-1/clarifications",
        {
            "generation": 2,
            "leaseId": "lease-1",
            "workerId": "worker-1",
            "questionId": "Q-1",
            "scopeRevision": "revision-1",
            "question": "Which database?",
            "options": ["Postgres", "SQLite"],
        },
    )


def test_submit_work_request_and_merge_receipt_post_bounded_bodies() -> None:
    """WorkRequest and merge receipt bodies pass through unchanged."""
    client, transport = client_with()
    request: dict[str, object] = {"id": "req-1", "type": "rework", "scope": "plan"}
    client.submit_work_request("task-1", request)
    client.record_merge_receipt(
        "task-1",
        generation=2,
        lease_id="lease-1",
        worker_id="worker-1",
        merged_sha=_HEAD,
        pr_head="e" * 40,
        pr_number=7,
        changed_paths=("src/app.py", "tests/test_app.py"),
        model_escalated=True,
        human_approved=True,
    )
    assert transport.calls == [
        ("POST", "/v1/factory/tasks/task-1/work-requests", request),
        (
            "POST",
            "/v1/factory/tasks/task-1/merge-receipt",
            {
                "generation": 2,
                "leaseId": "lease-1",
                "workerId": "worker-1",
                "mergedSha": _HEAD,
                "prHead": "e" * 40,
                "prNumber": 7,
                "changedPaths": ["src/app.py", "tests/test_app.py"],
                "modelEscalated": True,
                "humanApproved": True,
            },
        ),
    ]


def test_client_maps_error_envelopes_and_non_object_responses() -> None:
    """HTTP failures and malformed response objects become bounded errors."""
    client, _ = client_with([(404, {"error": "task_not_found"})])
    with pytest.raises(FactoryClientError) as captured:
        client.get_task("task-1")
    assert captured.value.status == 404
    assert captured.value.code == "task_not_found"

    fallback, _ = client_with([(503, {"detail": "unavailable"})])
    with pytest.raises(FactoryClientError) as captured_fallback:
        fallback.get_task("task-1")
    assert captured_fallback.value.code == "http_503"

    malformed, _ = client_with([(200, ["not", "an", "object"])])
    with pytest.raises(FactoryClientError) as captured_malformed:
        malformed.get_task("task-1")
    assert captured_malformed.value.code == "invalid_response"


@pytest.mark.parametrize(
    ("base_url", "token", "timeout", "match"),
    [
        ("ftp://example.test", "token", 1.0, "base URL"),
        ("http://user:pass@example.test", "token", 1.0, "base URL"),
        ("http://example.test?x=1", "token", 1.0, "base URL"),
        ("not a url", "token", 1.0, "base URL"),
        ("https://example.test", "", 1.0, "token"),
        ("https://example.test", "has space", 1.0, "token"),
        ("https://example.test", "token", 0.0, "timeout"),
    ],
)
def test_json_http_transport_rejects_invalid_configuration(
    base_url: str, token: str, timeout: float, match: str
) -> None:
    """Invalid URLs, tokens, and timeouts fail before any request."""
    with pytest.raises(ValueError, match=match):
        json_http_transport(base_url, token, timeout=timeout)


class _Handler(BaseHTTPRequestHandler):
    """Serve controlled HTTP responses for the transport tests."""

    protocol_version = "HTTP/1.0"

    def log_message(self, _format: str, *_args: Any) -> None:
        """Keep fixture logs out of test output."""

    def do_POST(self) -> None:
        """Echo the received bearer token and parsed JSON body."""
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else {}
        payload = {"authorization": self.headers.get("Authorization"), "body": body}
        self._send(200, payload)

    def do_GET(self) -> None:
        """Return one controlled response per path or task identifier."""
        path = self.path
        if path.startswith("/v1/factory/tasks/"):
            path = "/" + path.rsplit("/", 1)[-1]
        if path == "/ok":
            self._send(200, {"ok": True})
        elif path in {"/error", "/missing"}:
            self._send(404, {"error": "task_not_found"})
        elif path == "/bad":
            self.send_response(200)
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"bad")
        elif path == "/huge":
            payload = b"{" + b'"x":"' + b"a" * 1_100_000 + b'"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(404, {"error": "not_found"})

    def _send(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@contextmanager
def loopback_server() -> Iterator[str]:
    """Run one loopback HTTP fixture for transport tests."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host = server.server_address[0]
        port = server.server_address[1]
        if isinstance(host, bytes):
            host = host.decode("ascii")
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_json_http_transport_sends_bearer_and_decodes_json() -> None:
    """The production transport sends the bearer token and decodes JSON."""
    with loopback_server() as url:
        transport = json_http_transport(url, "secret-token", timeout=2.0)
        status, payload = transport("POST", "/echo", {"taskId": "task-1"})
    assert status == 200
    assert payload == {
        "authorization": "Bearer secret-token",
        "body": {"taskId": "task-1"},
    }


def test_json_http_transport_surfaces_http_errors_and_bounds() -> None:
    """Error envelopes, malformed JSON, oversized bodies, and redirects fail."""
    with loopback_server() as url:
        transport = json_http_transport(url, "secret-token", timeout=2.0)
        client = AgamemnonFactoryClient(url, "secret-token", transport=transport)
        assert client.get_task("ok") == {"ok": True}
        with pytest.raises(FactoryClientError) as missing:
            client.get_task("missing")
        assert missing.value.status == 404
        assert missing.value.code == "task_not_found"
        with pytest.raises(FactoryClientError) as malformed:
            client.get_task("bad")
        assert malformed.value.code == "invalid_response"
        with pytest.raises(FactoryClientError) as oversized:
            client.get_task("huge")
        assert oversized.value.code == "response_too_large"
        with pytest.raises(FactoryClientError) as redirected:
            client.get_task("redirect")
        assert redirected.value.status == 302
        assert redirected.value.code == "http_302"
        assert transport("GET", "/error", None) == (404, {"error": "task_not_found"})
