"""Call the Agamemnon factory API from one mesh worker.

The client is a bounded JSON-over-HTTP adapter. It sends bearer
authentication from an operator-provided token and never logs request bodies
or credentials. The transport seam is injectable for hermetic tests.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

Transport = Callable[[str, str, dict[str, object] | None], tuple[int, object]]
_MAX_RESPONSE_BYTES = 1_048_576


class FactoryClientError(RuntimeError):
    """Report one rejected or unavailable Agamemnon factory request.

    Attributes:
        status: HTTP status, or ``None`` when no response arrived.
        code: Stable error code from Agamemnon or the local transport.

    """

    def __init__(self, status: int | None, code: str) -> None:
        """Keep only the bounded status and error code."""
        super().__init__(code)
        self.status = status
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reject redirects instead of forwarding the bearer token."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        """Return ``None`` so urllib raises the redirect response."""
        return None


def _error_code(status: int, payload: object) -> str:
    if isinstance(payload, dict):
        code = payload.get("error")
        if isinstance(code, str) and 0 < len(code) <= 128:
            return code
    return f"http_{status}"


def json_http_transport(base_url: str, token: str, *, timeout: float = 30.0) -> Transport:
    """Build the production bounded JSON HTTP transport.

    Args:
        base_url: Agamemnon HTTP or HTTPS base URL without credentials.
        token: Bearer token from a private operator configuration.
        timeout: Per-request socket timeout in seconds.

    Returns:
        A transport callable accepting ``(method, path, body)``.

    Raises:
        ValueError: If the URL, token, or timeout is not acceptable.

    """
    parsed = urllib.parse.urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid Agamemnon base URL")
    if not token or len(token) > 2048 or any(ord(ch) < 33 or ord(ch) == 127 for ch in token):
        raise ValueError("invalid Agamemnon token")
    if timeout <= 0:
        raise ValueError("invalid HTTP timeout")
    root = base_url.rstrip("/")
    opener = urllib.request.build_opener(_NoRedirect())

    def transport(method: str, path: str, body: dict[str, object] | None) -> tuple[int, object]:
        data = (
            None
            if body is None
            else json.dumps(
                body, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
        )
        request = urllib.request.Request(
            root + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                status = response.status
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            status = error.code
            raw = error.read(_MAX_RESPONSE_BYTES + 1)
        except TimeoutError as error:
            raise FactoryClientError(None, "agamemnon_timeout") from error
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, TimeoutError):
                raise FactoryClientError(None, "agamemnon_timeout") from error
            raise FactoryClientError(None, "agamemnon_unreachable") from error
        except OSError as error:
            raise FactoryClientError(None, "agamemnon_unreachable") from error
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise FactoryClientError(status, "response_too_large")
        try:
            payload: object = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeError, json.JSONDecodeError) as error:
            raise FactoryClientError(status, "invalid_response") from error
        return status, payload

    return transport


class AgamemnonFactoryClient:
    """Send authenticated worker requests to the Agamemnon factory API."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: Transport | None = None,
    ) -> None:
        """Create one client with a production or injected transport."""
        self._transport = transport or json_http_transport(base_url, token, timeout=timeout)

    def _request(
        self, method: str, path: str, body: dict[str, object] | None = None
    ) -> dict[str, object]:
        status, payload = self._transport(method, path, body)
        if not 200 <= status < 300:
            raise FactoryClientError(status, _error_code(status, payload))
        if not isinstance(payload, dict):
            raise FactoryClientError(status, "invalid_response")
        return payload

    @staticmethod
    def _task_path(task_id: str, action: str = "") -> str:
        quoted = urllib.parse.quote(task_id, safe="")
        path = f"/v1/factory/tasks/{quoted}"
        return path if not action else f"{path}/{action}"

    def get_task(self, task_id: str) -> dict[str, object]:
        """Return the current durable factory task projection."""
        return self._request("GET", self._task_path(task_id))

    def claim(
        self,
        task_id: str,
        *,
        generation: int,
        role: str,
        agent_id: str,
        worker_id: str,
        session_id: str,
        lease_seconds: int = 300,
    ) -> dict[str, object]:
        """Acquire or idempotently renew the lease for one admitted generation."""
        return self._request(
            "POST",
            self._task_path(task_id, "claim"),
            {
                "generation": generation,
                "role": role,
                "agentId": agent_id,
                "workerId": worker_id,
                "sessionId": session_id,
                "leaseSeconds": lease_seconds,
            },
        )

    def heartbeat(
        self,
        task_id: str,
        *,
        generation: int,
        lease_id: str,
        worker_id: str,
    ) -> dict[str, object]:
        """Renew one worker lease while the agent context runs."""
        return self._request(
            "POST",
            self._task_path(task_id, "heartbeat"),
            {"generation": generation, "leaseId": lease_id, "workerId": worker_id},
        )

    def release(
        self,
        task_id: str,
        *,
        generation: int,
        lease_id: str,
        worker_id: str,
        reason: str,
    ) -> dict[str, object]:
        """Release a claim after an attempt does not reach a verdict."""
        return self._request(
            "POST",
            self._task_path(task_id, "release"),
            {
                "generation": generation,
                "leaseId": lease_id,
                "workerId": worker_id,
                "reason": reason,
            },
        )

    def record_artifact(
        self,
        task_id: str,
        *,
        generation: int,
        lease_id: str,
        worker_id: str,
        artifact_kind: str,
        artifact: str,
        pr_number: int | None = None,
    ) -> dict[str, object]:
        """Bind a stage artifact digest or PR head to the task."""
        body: dict[str, object] = {
            "generation": generation,
            "leaseId": lease_id,
            "workerId": worker_id,
            "artifactKind": artifact_kind,
            "artifact": artifact,
        }
        if pr_number is not None:
            body["prNumber"] = pr_number
        return self._request("POST", self._task_path(task_id, "artifacts"), body)

    def record_verdict(
        self,
        task_id: str,
        *,
        generation: int,
        lease_id: str,
        worker_id: str,
        verdict_id: str,
        kind: str,
        artifact: str,
        reviewer: str,
        author: str,
        findings_ref: str | None = None,
        findings: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Record an independent review verdict bound to the artifact."""
        body: dict[str, object] = {
            "generation": generation,
            "leaseId": lease_id,
            "workerId": worker_id,
            "verdictId": verdict_id,
            "kind": kind,
            "artifact": artifact,
            "reviewer": reviewer,
            "author": author,
        }
        if findings_ref is not None:
            body["findingsRef"] = findings_ref
        if findings is not None:
            body["findings"] = findings
        return self._request("POST", self._task_path(task_id, "verdicts"), body)

    def ask_clarification(
        self,
        task_id: str,
        *,
        generation: int,
        lease_id: str,
        worker_id: str,
        question_id: str,
        scope_revision: str,
        question: str,
        options: Sequence[str] = (),
    ) -> dict[str, object]:
        """Pause the task on one scoped clarification question."""
        return self._request(
            "POST",
            self._task_path(task_id, "clarifications"),
            {
                "generation": generation,
                "leaseId": lease_id,
                "workerId": worker_id,
                "questionId": question_id,
                "scopeRevision": scope_revision,
                "question": question,
                "options": list(options),
            },
        )

    def submit_work_request(self, task_id: str, request: dict[str, object]) -> dict[str, object]:
        """Submit a WorkRequest to Agamemnon admission."""
        return self._request("POST", self._task_path(task_id, "work-requests"), request)

    def record_merge_receipt(
        self,
        task_id: str,
        *,
        generation: int,
        lease_id: str,
        worker_id: str,
        merged_sha: str,
        pr_head: str,
        pr_number: int,
        changed_paths: Sequence[str] | None = None,
        model_escalated: bool = False,
        human_approved: bool = False,
    ) -> dict[str, object]:
        """Record the verified merged SHA and risk evidence for a drive-green claim."""
        body: dict[str, object] = {
            "generation": generation,
            "leaseId": lease_id,
            "workerId": worker_id,
            "mergedSha": merged_sha,
            "prHead": pr_head,
            "prNumber": pr_number,
        }
        if changed_paths is not None:
            body["changedPaths"] = list(changed_paths)
        if model_escalated:
            body["modelEscalated"] = True
        if human_approved:
            body["humanApproved"] = True
        return self._request("POST", self._task_path(task_id, "merge-receipt"), body)


__all__ = ["AgamemnonFactoryClient", "FactoryClientError", "Transport", "json_http_transport"]
