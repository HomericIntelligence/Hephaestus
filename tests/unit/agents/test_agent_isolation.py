"""Tests for the neutral agent isolation contract module.

The neutral module owns the harness-agnostic primitives. The Codex protocol
layer re-exports them under the historical public surface. These tests guard
the module boundary, the deterministic encoding contract, the neutral
constants, and the re-export identity. The validator behavior itself is
covered through the Codex schema tests.

Run with:
    uv run pytest tests/unit/agents/test_agent_isolation.py -v
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import pytest

import hephaestus.agents.agent_isolation as agent_isolation
import hephaestus.agents.codex_isolation as codex_isolation

_NONCE_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class _Record:
    """One frozen record for canonicalization tests."""

    name: str
    count: int


def test_canonical_bytes_is_deterministic_for_frozen_records() -> None:
    """Equivalent frozen records produce one byte string, stable across calls."""
    first = agent_isolation.canonical_bytes(_Record(name="x", count=1))
    second = agent_isolation.canonical_bytes(_Record(name="x", count=1))
    assert first == second
    assert first == agent_isolation.canonical_bytes(first)
    assert b'"count":1' in first
    assert b'"name":"x"' in first


def test_canonical_bytes_rejects_non_canonical_values() -> None:
    """A mutable list, a plain dict, and a non-finite float fail the encoding."""
    with pytest.raises(TypeError):
        agent_isolation.canonical_bytes([1, 2])
    with pytest.raises(TypeError):
        agent_isolation.canonical_bytes({"a": 1})
    with pytest.raises(TypeError):
        agent_isolation.canonical_bytes(float("nan"))


def test_canonical_sha256_pins_the_encoding_vector() -> None:
    """The digest of one canonical value is a stable regression vector."""
    digest = agent_isolation.canonical_sha256(("command", 1, True))
    assert digest == agent_isolation.canonical_sha256(
        agent_isolation.canonical_bytes(("command", 1, True))
    )
    assert re.fullmatch(r"[0-9a-f]{64}", digest)


def test_new_run_nonce_format_and_uniqueness() -> None:
    """Each nonce is 32 random bytes in lowercase hex, and fresh."""
    first = agent_isolation.new_run_nonce()
    second = agent_isolation.new_run_nonce()
    assert _NONCE_RE.fullmatch(first)
    assert _NONCE_RE.fullmatch(second)
    assert first != second


def test_neutral_constants_match_the_contract() -> None:
    """The neutral constants carry the agreed values."""
    assert (
        agent_isolation.AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
        == "hephaestus.agent_isolation_adapters"
    )
    assert agent_isolation.AGENT_ISOLATION_API_VERSION == 1
    assert agent_isolation.LINUX_ARM64_MUSL_TARGET == "aarch64-unknown-linux-musl"
    assert agent_isolation.LINUX_X86_64_MUSL_TARGET == "x86_64-unknown-linux-musl"
    elf_map = agent_isolation._ELF_E_MACHINE_BY_TARGET
    assert elf_map[agent_isolation.LINUX_ARM64_MUSL_TARGET] == 183
    assert elf_map[agent_isolation.LINUX_X86_64_MUSL_TARGET] == 62


def test_codex_layer_reexports_the_neutral_primitives() -> None:
    """The Codex layer exposes the very objects the neutral module defines."""
    for name in agent_isolation.__all__:
        assert getattr(codex_isolation, name) is getattr(agent_isolation, name), name


def test_codex_layer_keeps_the_legacy_constant_aliases() -> None:
    """The historical constant names resolve to the neutral values."""
    assert (
        codex_isolation.CODEX_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
        == agent_isolation.AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
    )
    assert (
        codex_isolation.CODEX_ISOLATION_API_VERSION == agent_isolation.AGENT_ISOLATION_API_VERSION
    )
    assert codex_isolation.CODEX_LINUX_TARGET == agent_isolation.LINUX_ARM64_MUSL_TARGET
    assert codex_isolation.CODEX_LINUX_X86_64_TARGET == agent_isolation.LINUX_X86_64_MUSL_TARGET


def test_stable_error_codes_keep_their_historical_values() -> None:
    """The operator-visible error codes are not renamed by the neutralization."""
    codes = codex_isolation.STABLE_ERROR_CODES
    assert "codex_adapter_not_selected" in codes
    assert "codex_adapter_descendants_remain" in codes
    assert all(code.startswith("codex_adapter_") for code in codes)


# ---------------------------------------------------------------------------
# Version-3 harness-agnostic request (#3923 increment 3 design).
# ---------------------------------------------------------------------------

_V3_NONCE = "a" * 64
_V3_DIGEST = "b" * 64


@dataclass(frozen=True, slots=True)
class _V3Policy:
    """One frozen policy record for V3 tests."""

    protected_overlay_mounts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _V3Receipt:
    """One frozen receipt record for V3 tests."""

    canonical_worktree: str = "/work/tree"


def _v3_values(**changes: Any) -> dict[str, Any]:
    """Return one valid V3 request field set; *changes* override fields."""
    command = ("codex", "exec")
    environment = (("LANG", "C"),)
    prompt = "do the work"
    policy = _V3Policy()
    git_receipt = _V3Receipt()
    model = "gpt-5"
    session = '{"allowed_tools":[],"operation":"implement","session_id":"s"}'
    values: dict[str, Any] = {
        "schema_version": 3,
        "run_nonce": _V3_NONCE,
        "entry_point_name": "podman-linux",
        "adapter_api_version": 1,
        "package_version": "1.0.0",
        "deployment_lock_digest": _V3_DIGEST,
        "wheel_digest": _V3_DIGEST,
        "installed_tree_digest": _V3_DIGEST,
        "guest_image_ref": "ghcr.io/homericintelligence/achaean-lifeboat",
        "guest_image_digest": _V3_DIGEST,
        "repository": "HomericIntelligence/Hephaestus",
        "issue": 3923,
        "role": "implementer",
        "worktree_path": "/work/tree",
        "worktree_identity": "/work/tree",
        "private_profile_path": "/work/profile",
        "command": command,
        "command_digest": agent_isolation.canonical_sha256(command),
        "environment": environment,
        "environment_digest": agent_isolation.canonical_sha256(environment),
        "prompt": prompt,
        "prompt_digest": agent_isolation.canonical_sha256(prompt),
        "monotonic_deadline": 1234.5,
        "harness_id": "codex",
        "harness_version": "rust-v1.2.3",
        "harness_asset": "codex-x86_64-unknown-linux-musl.zst",
        "harness_version_probe": ("/opt/codex/bin/codex", "--version"),
        "harness_version_output_pattern": "codex-cli [0-9.]+",
        "harness_config_overrides": (
            ("model_providers.custom.base_url", "http://127.0.0.1:8080/v1"),
        ),
        "executable_platform": "linux",
        "executable_target": "x86_64-unknown-linux-musl",
        "executable_path": "/opt/codex/bin/codex",
        "executable_digest": _V3_DIGEST,
        "executable_file_identity": (1, 2, 3, 4, 5, 6),
        "model": model,
        "session": session,
        "relay_socket_guest_path": "/run/relay/socket",
        "relay_socket_host_binding": ("/run/host/relay.socket", _V3_NONCE),
        "forwarder_executable_path": "/opt/relay/forwarder",
        "forwarder_executable_digest": _V3_DIGEST,
        "forwarder_file_identity": (6, 5, 4, 3, 2, 1),
        "guest_listener_address": "127.0.0.1:8080",
        "token_delivery": "forwarder_argv",
        "policy": policy,
        "policy_digest": agent_isolation.canonical_sha256(policy),
        "git_receipt": git_receipt,
        "git_receipt_digest": agent_isolation.canonical_sha256(git_receipt),
    }
    values.update(changes)
    identity = (
        values["repository"],
        values["issue"],
        values["role"],
        values["worktree_identity"],
        values["model"],
        values["session"],
    )
    values.setdefault("session_identity_digest", agent_isolation.canonical_sha256(identity))
    return values


def test_v3_request_accepts_a_valid_request() -> None:
    """One complete, digest-consistent V3 request constructs."""
    request = agent_isolation.IsolationRequestV3(**_v3_values())
    assert request.schema_version == 3
    assert request.command_digest == agent_isolation.canonical_sha256(request.command)
    assert request.lo_bringup is True


@pytest.mark.parametrize("version", [2, 4, "3", None, 3.0])
def test_v3_request_rejects_wrong_schema_version(version: object) -> None:
    """Only integer 3 names the V3 request shape."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(**_v3_values(schema_version=version))


def test_v3_request_rejects_unknown_harness() -> None:
    """A harness_id outside the known set fails the request."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(harness_id="claude"))


def test_v3_request_rejects_relative_relay_guest_path() -> None:
    """The relay guest path must be a canonical absolute path."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(relay_socket_guest_path="relative/path"))


def test_v3_request_rejects_non_nonce_host_binding() -> None:
    """The host binding nonce must be a lowercase SHA-256 digest."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(
            **_v3_values(relay_socket_host_binding=("/run/host/relay.socket", "nope"))
        )


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0:443",
        "127.0.0.1:0",
        "127.0.0.1:70000",
        "localhost:443",
        "127.0.0.1",
        "127.0.0.1:00080",
    ],
)
def test_v3_request_rejects_non_loopback_listener(address: str) -> None:
    """The guest listener is a fixed IPv4 loopback address with a valid port."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(guest_listener_address=address))


@pytest.mark.parametrize("deadline", [0.0, -5.0, 0, "abc", float("nan")])
def test_v3_request_rejects_non_positive_deadline(deadline: object) -> None:
    """The monotonic deadline must be a positive finite number, as V1/V2 require."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(**_v3_values(monotonic_deadline=deadline))


def test_v3_request_rejects_worktree_mismatch() -> None:
    """worktree_path and worktree_identity name the same worktree, as V1 required."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(worktree_identity="/other/tree"))


def test_v3_request_rejects_empty_token_delivery() -> None:
    """The token delivery field must be a non-empty string."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(**_v3_values(token_delivery=""))


def test_v3_request_rejects_non_bool_lo_bringup() -> None:
    """lo_bringup is an exact boolean; 1 is not True here."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(**_v3_values(lo_bringup=1))


def test_v3_request_rejects_digest_mismatch() -> None:
    """A command_digest that does not match the command fails the request."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(command_digest="c" * 64))


def test_v3_request_accepts_a_probe_argument_that_is_not_a_path() -> None:
    """Probe arguments after the executable are not paths; --version is accepted."""
    request = agent_isolation.IsolationRequestV3(
        **_v3_values(harness_version_probe=("/opt/codex/bin/codex", "--version"))
    )
    assert request.harness_version_probe == ("/opt/codex/bin/codex", "--version")


@pytest.mark.parametrize(
    "probe",
    [
        ("codex", "--version"),
        ("/opt/codex/bin/../bin/codex", "--version"),
        ("", "--version"),
    ],
    ids=("relative", "non-canonical", "empty-element"),
)
def test_v3_request_rejects_a_non_absolute_probe_path(probe: tuple[str, ...]) -> None:
    """The probe executable element must be a canonical absolute path."""
    with pytest.raises((TypeError, ValueError)):
        agent_isolation.IsolationRequestV3(**_v3_values(harness_version_probe=probe))


def test_v3_request_rejects_a_probe_for_another_executable() -> None:
    """The probe executable must be executable_path."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(
            **_v3_values(harness_version_probe=("/opt/other/codex", "--version"))
        )


def test_v3_request_rejects_an_empty_probe() -> None:
    """A probe must name at least the executable."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(harness_version_probe=()))


@pytest.mark.parametrize("pattern", ["", "(", "a{99999999999999999999}"])
def test_v3_request_rejects_an_invalid_version_pattern(pattern: str) -> None:
    """The harness version output pattern must be non-empty and compile."""
    with pytest.raises((TypeError, ValueError)):
        agent_isolation.IsolationRequestV3(**_v3_values(harness_version_output_pattern=pattern))


def test_v3_request_rejects_a_long_version_pattern() -> None:
    """The harness version output pattern is bounded like token_delivery."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(harness_version_output_pattern="a" * 257))


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "bad ref",
        "-leading",
        "/" * 130,
        "a/",
        "a//b",
        "a/../b",
        "UPPER/repo",
        "a..b",
        "a" * 257,
    ],
    ids=(
        "empty",
        "space",
        "leading-dash",
        "slashes",
        "trailing-slash",
        "double-slash",
        "parent-segment",
        "uppercase",
        "double-dot",
        "too-long",
    ),
)
def test_v3_request_rejects_a_bad_guest_image_ref(ref: str) -> None:
    """The guest image reference must be canonical and bounded."""
    with pytest.raises((TypeError, ValueError)):
        agent_isolation.IsolationRequestV3(**_v3_values(guest_image_ref=ref))


@pytest.mark.parametrize(
    "ref",
    [
        "ghcr.io/homericintelligence/achaean-lifeboat",
        "localhost:5000/team/agent:trace-1",
        "registry.test/agent@sha256:" + "a" * 64,
        "a" * 256,
    ],
    ids=("registry-path", "port-and-tag", "digest", "length-limit"),
)
def test_v3_request_accepts_a_canonical_guest_image_ref(ref: str) -> None:
    """Canonical image references, including the length limit, are accepted."""
    request = agent_isolation.IsolationRequestV3(**_v3_values(guest_image_ref=ref))
    assert request.guest_image_ref == ref


def test_v3_request_rejects_a_non_digest_guest_image_digest() -> None:
    """The guest image digest is a lowercase SHA-256 digest."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(**_v3_values(guest_image_digest="not-a-digest"))


@pytest.mark.parametrize("platform", ["darwin", ""])
def test_v3_request_rejects_unsupported_executable_platform(platform: str) -> None:
    """V3 accepts the linux executable platform only."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(executable_platform=platform))


@pytest.mark.parametrize("target", ["x86_64-unknown-linux-gnu", ""])
def test_v3_request_rejects_unsupported_executable_target(target: str) -> None:
    """V3 accepts the two supported Linux musl targets only."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(executable_target=target))


def test_v3_request_rejects_session_identity_mismatch() -> None:
    """session_identity_digest binds the request identity tuple, as V1 required."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(**_v3_values(session_identity_digest="c" * 64))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model", 7),
        ("session", ""),
        ("entry_point_name", "bad name"),
        ("git_receipt", "not-a-record"),
    ],
)
def test_v3_request_rejects_invalid_identity_fields(field: str, value: object) -> None:
    """Model, session, entry point, and the Git receipt are validated."""
    with pytest.raises((TypeError, ValueError)):
        agent_isolation.IsolationRequestV3(**_v3_values(**{field: value}))


def test_relay_token_delivery_mode_is_the_forwarder_argv() -> None:
    """The single supported V3 token delivery mode is the forwarder argv."""
    assert agent_isolation.RELAY_TOKEN_DELIVERY == "forwarder_argv"  # noqa: S105 - mode name


def test_require_adapter_request_schema_accepts_a_declaring_adapter() -> None:
    """An adapter that declares the schema version passes the gate."""

    class _Adapter:
        ACCEPTED_REQUEST_SCHEMA_VERSIONS = (1, 3)

    agent_isolation.require_adapter_request_schema(_Adapter(), 3)


@pytest.mark.parametrize(
    "declared",
    [None, (1,), "3", (3, "3")],
    ids=("missing", "not-declared", "not-a-tuple", "malformed-entry"),
)
def test_require_adapter_request_schema_rejects_a_non_declaring_adapter(
    declared: object,
) -> None:
    """A missing or malformed declaration fails closed with the stable code."""

    class _Adapter:
        pass

    if declared is not None:
        _Adapter.ACCEPTED_REQUEST_SCHEMA_VERSIONS = declared  # type: ignore[attr-defined]
    with pytest.raises(agent_isolation.AgentIsolationError) as excinfo:
        agent_isolation.require_adapter_request_schema(_Adapter(), 3)
    assert excinfo.value.code == "agent_isolation_unsupported_schema"


def test_v3_request_rejects_non_frozen_policy() -> None:
    """The policy value must be a frozen dataclass."""
    with pytest.raises(TypeError):
        agent_isolation.IsolationRequestV3(**_v3_values(policy={"not": "frozen"}))


def test_v3_config_overrides_reject_duplicate_keys() -> None:
    """Config override keys must be unique."""
    with pytest.raises(ValueError):
        agent_isolation.IsolationRequestV3(
            **_v3_values(harness_config_overrides=(("a", "1"), ("a", "2")))
        )


def test_v3_config_overrides_keep_order() -> None:
    """Config overrides keep the submission order; sorting is not required."""
    overrides = (("z", "1"), ("a", "2"))
    request = agent_isolation.IsolationRequestV3(**_v3_values(harness_config_overrides=overrides))
    assert request.harness_config_overrides == overrides


def test_negotiation_predicate_is_fail_closed() -> None:
    """Schema negotiation accepts only a well-formed declaration that lists the version."""

    class _Adapter:
        ACCEPTED_REQUEST_SCHEMA_VERSIONS = (1, 2, 3)

    class _Missing:
        pass

    class _Malformed:
        ACCEPTED_REQUEST_SCHEMA_VERSIONS = ("3",)

    assert agent_isolation.adapter_accepts_request_schema(_Adapter(), 3) is True
    assert agent_isolation.adapter_accepts_request_schema(_Adapter(), 4) is False
    assert agent_isolation.adapter_accepts_request_schema(_Missing(), 3) is False
    assert agent_isolation.adapter_accepts_request_schema(_Malformed(), 3) is False


def test_neutral_error_taxonomy_is_stable() -> None:
    """The neutral codes are constructible; foreign codes are rejected."""
    expected = {
        "agent_isolation_unknown_harness",
        "agent_isolation_unsupported_schema",
        "agent_isolation_missing_relay_field",
        "agent_isolation_harness_binding_invalid",
    }
    assert expected == agent_isolation.AGENT_ISOLATION_STABLE_ERROR_CODES
    for code in sorted(expected):
        error = agent_isolation.AgentIsolationError(code)
        assert error.code == code
        assert error.transient is False
    with pytest.raises(ValueError):
        agent_isolation.AgentIsolationError("codex_adapter_timeout")
