"""Behavior tests for the nonce-bound provider relay."""

from __future__ import annotations

import pytest
from agent_isolation_adapter.relay import (
    ProviderRelay,
    RelayError,
    RelayPolicy,
    relay_command,
)

_ENDPOINT = "https://provider.example.invalid/v1/messages"
_OTHER = "https://attacker.example.invalid/v1/messages"
_NONCE = "a" * 32
_CREDENTIAL = "not-a-real-credential"


def _policy() -> RelayPolicy:
    return RelayPolicy(allowed_endpoints=(_ENDPOINT,), max_body_bytes=4096)


def test_relay_releases_a_credential_only_to_an_allowlisted_endpoint() -> None:
    """The armed credential is returned for an allowlisted endpoint and nonce."""
    relay = ProviderRelay(_policy())
    relay.arm(_NONCE, _CREDENTIAL)
    assert relay.token_for(_ENDPOINT, _NONCE) == _CREDENTIAL


def test_relay_rejects_an_unlisted_endpoint() -> None:
    """A destination outside the allowlist cannot receive the credential."""
    relay = ProviderRelay(_policy())
    relay.arm(_NONCE, _CREDENTIAL)
    with pytest.raises(RelayError):
        relay.token_for(_OTHER, _NONCE)
    assert relay.token_for(_ENDPOINT, _NONCE) == _CREDENTIAL


def test_relay_rejects_a_wrong_nonce() -> None:
    """A different run nonce cannot receive the armed credential."""
    relay = ProviderRelay(_policy())
    relay.arm(_NONCE, _CREDENTIAL)
    with pytest.raises(RelayError):
        relay.token_for(_ENDPOINT, "b" * 32)


def test_relay_clears_the_credential_after_success() -> None:
    """Close removes the credential so a later request cannot reuse it."""
    relay = ProviderRelay(_policy())
    relay.arm(_NONCE, _CREDENTIAL)
    relay.close()
    with pytest.raises(RelayError):
        relay.token_for(_ENDPOINT, _NONCE)


def test_relay_clears_the_credential_on_failure() -> None:
    """A failed operation removes the credential through the context manager."""
    relay = ProviderRelay(_policy())
    with pytest.raises(RuntimeError):
        with relay:
            relay.arm(_NONCE, _CREDENTIAL)
            raise RuntimeError("operation failed")
    with pytest.raises(RelayError):
        relay.token_for(_ENDPOINT, _NONCE)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://provider.example.invalid:0/v1/messages",
        "https://provider.example.invalid:65536/v1/messages",
        "https://provider.example.invalid:99999/v1/messages",
        "https://provider.example.invalid/" + "a" * 300,
        "https://PLACEHOLDER.invalid/provider",
        "https://provider.example.invalid/"
        + "é" * (256 - len("https://provider.example.invalid/")),
    ],
    ids=(
        "port-zero",
        "port-over-65535",
        "port-five-digits",
        "over-length",
        "placeholder-host",
        "multibyte-over-byte-bound",
    ),
)
def test_relay_policy_rejects_an_out_of_bounds_endpoint(endpoint: str) -> None:
    """The relay policy bounds the endpoint port and total length."""
    with pytest.raises(RelayError, match="relay_endpoint_invalid"):
        RelayPolicy(allowed_endpoints=(endpoint,), max_body_bytes=4096)


def test_relay_policy_accepts_endpoint_boundaries() -> None:
    """The relay policy accepts the maximum port and endpoint length."""
    max_length = "https://provider.example.invalid/" + "a" * (
        256 - len("https://provider.example.invalid/")
    )
    for endpoint in ("https://provider.example.invalid:65535/v1/messages", max_length):
        policy = RelayPolicy(allowed_endpoints=(endpoint,), max_body_bytes=4096)
        assert policy.allowed_endpoints == (endpoint,)


def test_relay_command_has_no_credential_or_shell() -> None:
    """The fixed relay command never carries the credential or a shell."""
    args = relay_command("registry.invalid/relay@sha256:" + "a" * 64, _NONCE, 8080)
    assert _CREDENTIAL not in args
    assert all(" " not in part for part in args)
    assert "sh" not in args
    assert "bash" not in args


def test_container_entry_commands_dispatch_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image entry point supports the runtime, relay, and auth roles."""
    import agent_isolation_adapter.container_relay as relay_module

    calls: list[tuple[str, object]] = []

    def record(kind: str, payload: object) -> int:
        calls.append((kind, payload))
        return 0

    monkeypatch.setattr(
        relay_module,
        "_run_container_runtime",
        lambda: record("runtime", None),
    )
    monkeypatch.setattr(
        relay_module,
        "_run_container_relay",
        lambda environment: record("relay", environment),
    )
    monkeypatch.setattr(
        relay_module,
        "_receive_container_auth",
        lambda environment, raw: record("auth", (environment, raw)),
    )
    environment = {
        "CODEX_RELAY_NONCE": _NONCE,
        "CODEX_RELAY_ENDPOINT": _ENDPOINT,
        "CODEX_RELAY_ENDPOINTS": f'["{_ENDPOINT}"]',
    }

    assert relay_module.main(["runtime"], environ={}) == 0
    assert relay_module.main(["relay"], environ=environment) == 0
    assert (
        relay_module.main(
            ["relay", "--receive-auth"],
            environ=environment,
            stdin_data=b'{"credential":"secret","nonce":"' + _NONCE.encode() + b'"}',
        )
        == 0
    )
    assert calls[0] == ("runtime", None)
    assert calls[1] == ("relay", environment)
    assert calls[2][0] == "auth"
    assert _CREDENTIAL not in str(calls)


def test_container_auth_frame_rejects_invalid_json_and_credentials() -> None:
    """The relay control boundary accepts only one bounded credential frame."""
    import agent_isolation_adapter.container_relay as relay_module

    with pytest.raises(RelayError, match="relay_config_invalid"):
        relay_module._decode_credential_frame(b"{}")
    with pytest.raises(RelayError, match="relay_credential_invalid"):
        relay_module._decode_credential_frame(
            b'{"credential":"","nonce":"' + _NONCE.encode() + b'"}'
        )
    with pytest.raises(RelayError, match="relay_nonce_invalid"):
        relay_module._decode_credential_frame(b'{"credential":"secret","nonce":"bad"}')
    with pytest.raises(RelayError, match="relay_credential_invalid"):
        relay_module._decode_credential_frame(
            b'{"credential":"two words","nonce":"' + _NONCE.encode() + b'"}'
        )
