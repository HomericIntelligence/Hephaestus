"""Nonce-bound provider relay with memory-only temporary authentication."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Self

_NONCE_RE = re.compile(r"[0-9a-f]{32,128}\Z")
_URL_MAX_LENGTH = 256
_URL_RE = re.compile(r"https://([A-Za-z0-9.-]+)(?::([1-9][0-9]{0,4}))?(?:/[^\s]*)?\Z")
_MAX_BODY_BYTES = 1024 * 1024


class RelayError(RuntimeError):
    """Report one fail-closed relay policy failure."""

    def __init__(self, code: str) -> None:
        """Store one stable, credential-free error code."""
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RelayPolicy:
    """Allowlist and size limit for one provider relay."""

    allowed_endpoints: tuple[str, ...]
    max_body_bytes: int

    def __post_init__(self) -> None:
        """Validate the policy at construction time."""
        if not self.allowed_endpoints:
            raise RelayError("relay_allowlist_empty")
        for endpoint in self.allowed_endpoints:
            if (
                not isinstance(endpoint, str)
                or len(endpoint.encode("utf-8")) > _URL_MAX_LENGTH
                or endpoint.count("https://") != 1
            ):
                raise RelayError("relay_endpoint_invalid")
            match = _URL_RE.fullmatch(endpoint)
            if (
                match is None
                or match.group(1).lower().startswith("placeholder")
                or (match.group(2) is not None and int(match.group(2)) > 65535)
            ):
                raise RelayError("relay_endpoint_invalid")
        if not isinstance(self.max_body_bytes, int) or isinstance(self.max_body_bytes, bool):
            raise RelayError("relay_body_limit_invalid")
        if not 1 <= self.max_body_bytes <= _MAX_BODY_BYTES:
            raise RelayError("relay_body_limit_invalid")


class ProviderRelay:
    """Hold one temporary credential in memory and release it by exact binding."""

    def __init__(self, policy: RelayPolicy) -> None:
        """Create a relay that holds no credential."""
        if not isinstance(policy, RelayPolicy):
            raise RelayError("relay_policy_invalid")
        self._policy = policy
        self._credential: str | None = None
        self._nonce: str | None = None

    def arm(self, nonce: str, credential: str) -> None:
        """Store one credential bound to one run nonce."""
        if self._credential is not None:
            raise RelayError("relay_already_armed")
        if not isinstance(nonce, str) or _NONCE_RE.fullmatch(nonce) is None:
            raise RelayError("relay_nonce_invalid")
        if not isinstance(credential, str) or not credential:
            raise RelayError("relay_credential_invalid")
        self._nonce = nonce
        self._credential = credential

    def token_for(self, endpoint: str, nonce: str) -> str:
        """Return the credential only for the armed nonce and an allowed endpoint."""
        if self._credential is None or self._nonce is None:
            raise RelayError("relay_not_armed")
        if nonce != self._nonce:
            raise RelayError("relay_nonce_mismatch")
        if endpoint not in self._policy.allowed_endpoints:
            raise RelayError("relay_endpoint_not_allowed")
        return self._credential

    def close(self) -> None:
        """Remove the credential from memory."""
        self._credential = None
        self._nonce = None

    def __enter__(self) -> Self:
        """Enter the guarded operation."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Remove the credential on success, failure, cancellation, or timeout."""
        self.close()


def relay_command(image: str, nonce: str, port: int) -> tuple[str, ...]:
    """Build the fixed relay container command without a credential or shell."""
    if not isinstance(image, str) or not image:
        raise RelayError("relay_image_invalid")
    if _NONCE_RE.fullmatch(nonce) is None:
        raise RelayError("relay_nonce_invalid")
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        raise RelayError("relay_port_invalid")
    return (
        "podman",
        "run",
        "--rm",
        "--read-only",
        "--network",
        "relay-egress",
        "--name",
        f"codex-relay-{nonce[:24]}",
        "--env",
        f"CODEX_RELAY_NONCE={nonce}",
        "--publish",
        f"127.0.0.1:{port}:{port}",
        image,
        "relay",
    )
