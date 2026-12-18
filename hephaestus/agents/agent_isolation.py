"""Define the harness-agnostic primitives of the agent isolation contract.

This module holds the pieces of the isolation contract that do not depend on
any one harness. It carries the canonical value encoding, the run nonce, the
field validators, the file identity types, and the guest target constants.

The Codex-specific protocol layer lives in
``hephaestus.agents.codex_isolation``. It builds on these primitives and adds
the Codex release parsing, the versioned request, prepared, and result
schemas, the stable error taxonomy, and the guest executable staging.

The stable error code values keep their historical ``codex_adapter_*`` names.
They are operator-visible contract values. This module does not rename them.
A harness-agnostic error taxonomy arrives with the harness-agnostic protocol.

Usage:
    from hephaestus.agents.agent_isolation import (
        AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP,
        canonical_sha256,
        new_run_nonce,
    )
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, fields, is_dataclass
from typing import cast

# The entry-point group where isolation adapters register. Adapters publish
# their factory under this group; admission resolves the locked entry point.
# path-reference-exempt: entry-point group name, not a module path.
AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP = "hephaestus.agent_isolation_adapters"

# The adapter protocol API version. Locks bind this value. The version numbers
# the protocol shape, not the package identity.
AGENT_ISOLATION_API_VERSION = 1

# The version-3 request schema version. V3 is the harness-agnostic request
# contract (#3923 increment 3). V1 and V2 stay frozen.
AGENT_ISOLATION_V3_SCHEMA_VERSION = 3

# The supported V3 provider relay token delivery: the per-run token travels
# on the guest forwarder argv. The guest never sees the provider credential.
RELAY_TOKEN_DELIVERY = "forwarder_argv"  # noqa: S105  # nosec B105 - delivery mode name, not a secret

# The guest-side relay contract values a V3 request carries: the unix socket
# path the adapter bind-mounts into the guest and the fixed loopback listener
# address the guest forwarder serves.
ISOLATION_RELAY_GUEST_SOCKET = "/run/relay/relay.sock"
ISOLATION_RELAY_GUEST_LISTENER = "127.0.0.1:8080"

# The harness identifiers a V3 request may name. A new harness joins this set
# together with its binding module; the neutral request never grows a
# harness-specific field.
_KNOWN_HARNESSES = frozenset({"codex"})

# Supported guest executable targets. A target names the CPU architecture and
# the C runtime of one staged guest executable.
LINUX_ARM64_MUSL_TARGET = "aarch64-unknown-linux-musl"
LINUX_X86_64_MUSL_TARGET = "x86_64-unknown-linux-musl"

# ELF e_machine values for the supported Linux targets.
_ELF_E_MACHINE_BY_TARGET = {
    LINUX_ARM64_MUSL_TARGET: 183,
    LINUX_X86_64_MUSL_TARGET: 62,
}

_EXECUTABLE_COPY_CHUNK_SIZE = 1024 * 1024

_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_ENTRY_POINT_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})?\Z")
_LOOPBACK_RE = re.compile(r"127\.0\.0\.1:([1-9][0-9]{0,4})\Z")
# Canonical image reference: lowercase registry/name segments joined by single
# slashes, an optional registry port, an optional tag, and an optional
# sha256 digest. Empty segments, dot segments, and uppercase never match.
_REF_RE = re.compile(
    r"(?:[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,126})?(?:@sha256:[0-9a-f]{64})?\Z"
)
_REF_MAX_LENGTH = 256
_VERSION_PATTERN_MAX_LENGTH = 256

_FILE_IDENTITY_LENGTH = 6
FileIdentity = tuple[int, int, int, int, int, int]
StringPairs = tuple[tuple[str, str], ...]
NamedFileIdentities = tuple[tuple[str, FileIdentity], ...]


def _is_exact_int(value: object) -> bool:
    return type(value) is int


def _is_number(value: object) -> bool:
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


def _require_schema_version(value: object) -> None:
    if not _is_exact_int(value) or value != 1:
        raise TypeError("schema_version must be integer 1")


def _require_string(value: object, field_name: str, *, allow_empty: bool = False) -> None:
    if type(value) is not str or (not allow_empty and not value):
        raise TypeError(f"{field_name} must be a string")


def _require_digest(value: object, field_name: str) -> None:
    if type(value) is not str or _DIGEST_RE.fullmatch(value) is None:
        raise TypeError(f"{field_name} must be a lowercase SHA-256 digest")


def _require_nonce(value: object, field_name: str) -> None:
    _require_digest(value, field_name)


def _require_absolute_path(value: object, field_name: str) -> None:
    _require_string(value, field_name)
    path = cast(str, value)
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ValueError(f"{field_name} must be a canonical absolute path")


def _require_string_tuple(value: object, field_name: str) -> None:
    if type(value) is not tuple or any(type(item) is not str or not item for item in value):
        raise TypeError(f"{field_name} must be a tuple of strings")


def _require_path_tuple(value: object, field_name: str) -> None:
    _require_string_tuple(value, field_name)
    for item in cast(tuple[str, ...], value):
        _require_absolute_path(item, field_name)


def _require_file_identity(value: object, field_name: str) -> None:
    if (
        type(value) is not tuple
        or len(value) != _FILE_IDENTITY_LENGTH
        or any(not _is_exact_int(item) or item < 0 for item in value)
    ):
        raise TypeError(f"{field_name} must be an immutable file identity")


def _require_string_pairs(value: object, field_name: str, *, digests: bool = False) -> None:
    if type(value) is not tuple:
        raise TypeError(f"{field_name} must be an immutable tuple")
    pairs = cast(tuple[object, ...], value)
    keys: list[str] = []
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 2:
            raise TypeError(f"{field_name} must contain pairs")
        key, item = pair
        _require_string(key, field_name)
        if digests:
            _require_digest(item, field_name)
        else:
            _require_string(item, field_name, allow_empty=True)
        keys.append(cast(str, key))
    if keys != sorted(keys) or len(keys) != len(set(keys)):
        raise ValueError(f"{field_name} must have sorted unique keys")


def _require_named_identities(value: object, field_name: str) -> None:
    if type(value) is not tuple:
        raise TypeError(f"{field_name} must be an immutable tuple")
    keys: list[str] = []
    for pair in cast(tuple[object, ...], value):
        if type(pair) is not tuple or len(pair) != 2:
            raise TypeError(f"{field_name} must contain pairs")
        key, identity = pair
        _require_string(key, field_name)
        _require_file_identity(identity, field_name)
        keys.append(cast(str, key))
    if keys != sorted(keys) or len(keys) != len(set(keys)):
        raise ValueError(f"{field_name} must have sorted unique keys")


def _require_schema_version_v3(value: object) -> None:
    if not _is_exact_int(value) or value != AGENT_ISOLATION_V3_SCHEMA_VERSION:
        raise TypeError("schema_version must be integer 3")


def _require_harness_id(value: object) -> None:
    _require_string(value, "harness_id")
    if value not in _KNOWN_HARNESSES:
        raise ValueError(f"harness_id {value!r} is not a known harness")


def _require_ordered_pairs(value: object, field_name: str) -> None:
    """Validate ordered key/value pairs. Keys must be unique; order is kept."""
    if type(value) is not tuple:
        raise TypeError(f"{field_name} must be an immutable tuple")
    keys: list[str] = []
    for pair in cast(tuple[object, ...], value):
        if type(pair) is not tuple or len(pair) != 2:
            raise TypeError(f"{field_name} must contain pairs")
        key, item = pair
        _require_string(key, field_name)
        if type(item) is not str:
            raise TypeError(f"{field_name} values must be strings")
        keys.append(cast(str, key))
    if len(keys) != len(set(keys)):
        raise ValueError(f"{field_name} must have unique keys")


def _require_relay_socket_binding(value: object, field_name: str) -> None:
    if type(value) is not tuple or len(value) != 2:
        raise TypeError(f"{field_name} must be a (socket path, nonce) pair")
    socket_path, nonce = cast(tuple[object, object], value)
    _require_absolute_path(socket_path, field_name)
    _require_nonce(nonce, field_name)


def _require_loopback_address(value: object, field_name: str) -> None:
    _require_string(value, field_name)
    match = _LOOPBACK_RE.fullmatch(cast(str, value))
    if match is None:
        raise ValueError(f"{field_name} must be 127.0.0.1 with a valid port")
    port = int(match.group(1))
    if not 1 <= port <= 65535:
        raise ValueError(f"{field_name} port is out of range")


def _require_token_delivery(value: object, field_name: str) -> None:
    _require_string(value, field_name)
    if len(cast(str, value)) > 256:
        raise ValueError(f"{field_name} is too long")


def _require_frozen_record(value: object, field_name: str) -> None:
    if not is_dataclass(value) or isinstance(value, type):
        raise TypeError(f"{field_name} must be a frozen dataclass")
    parameters = getattr(type(value), "__dataclass_params__", None)
    if parameters is None or not parameters.frozen:
        raise TypeError(f"{field_name} must be frozen")


def _require_ref(value: object, field_name: str) -> None:
    if type(value) is not str or len(value) > _REF_MAX_LENGTH or _REF_RE.fullmatch(value) is None:
        raise ValueError(f"{field_name} must be a canonical image reference")


def _require_entry_point_name(value: object) -> None:
    if type(value) is not str or _ENTRY_POINT_RE.fullmatch(value) is None:
        raise TypeError("entry_point_name must be a valid entry point name")


def _require_version_pattern(value: object) -> None:
    _require_string(value, "harness_version_output_pattern")
    pattern = cast(str, value)
    if len(pattern) > _VERSION_PATTERN_MAX_LENGTH:
        raise ValueError("harness_version_output_pattern is too long")
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise ValueError("harness_version_output_pattern does not compile") from exc


def _canonical_value(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        parameters = getattr(type(value), "__dataclass_params__", None)
        if parameters is None or not parameters.frozen:
            raise TypeError("Canonical records must be frozen")
        return {field.name: _canonical_value(getattr(value, field.name)) for field in fields(value)}
    if type(value) is tuple:
        return [_canonical_value(item) for item in cast(tuple[object, ...], value)]
    if type(value) in {str, int, bool} or value is None:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise TypeError("Canonical floats must be finite")
        return value
    raise TypeError("The value is not canonical")


def canonical_bytes(value: object) -> bytes:
    """Return the unique UTF-8 bytes for one frozen protocol value."""
    if type(value) is bytes:
        return value
    normalized = _canonical_value(value)
    return json.dumps(
        normalized,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def canonical_sha256(value: object) -> str:
    """Return the SHA-256 digest of one canonical value."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def new_run_nonce() -> str:
    """Return a fresh 32-byte host nonce in lowercase hexadecimal."""
    return os.urandom(32).hex()


# The stable, harness-agnostic error codes. They arrive with the V3 protocol
# and keep the agent_isolation_* prefix. The historical codex_adapter_* codes
# stay in the Codex layer and are not renamed.
AGENT_ISOLATION_STABLE_ERROR_CODES = frozenset(
    {
        "agent_isolation_unknown_harness",
        "agent_isolation_unsupported_schema",
        "agent_isolation_missing_relay_field",
        "agent_isolation_harness_binding_invalid",
    }
)


class AgentIsolationError(RuntimeError):
    """Report one stable, harness-agnostic isolation failure."""

    def __init__(self, code: str) -> None:
        """Initialize the error with one stable neutral code."""
        if code not in AGENT_ISOLATION_STABLE_ERROR_CODES:
            raise ValueError("The agent isolation error code is not valid")
        self.code = code
        self.transient = False
        super().__init__(code)


# An adapter module declares the request schema versions it accepts under this
# attribute. The host sends a request schema only to an adapter that declares
# it; a missing or malformed declaration fails closed.
REQUEST_SCHEMA_VERSIONS_ATTRIBUTE = "ACCEPTED_REQUEST_SCHEMA_VERSIONS"


def adapter_accepts_request_schema(adapter: object, version: int) -> bool:
    """Return True when the adapter declares *version* among its schemas."""
    declared = getattr(adapter, REQUEST_SCHEMA_VERSIONS_ATTRIBUTE, None)
    if type(declared) is not tuple:
        return False
    if not all(_is_exact_int(item) for item in cast(tuple[object, ...], declared)):
        return False
    return _is_exact_int(version) and version in declared


def require_adapter_request_schema(adapter: object, version: int) -> None:
    """Raise AgentIsolationError when the adapter does not declare *version*."""
    if not adapter_accepts_request_schema(adapter, version):
        raise AgentIsolationError("agent_isolation_unsupported_schema")


@dataclass(frozen=True, slots=True)
class IsolationRequestV3:
    """Bind the accepted version-3 harness-agnostic request field set.

    The request describes what the guest must run. A harness binding module
    validates the harness-specific fields (``harness_id``, ``harness_asset``,
    ``harness_version``, ``role``) against its own harness. V1 and V2 stay
    frozen; this shape is additive.
    """

    schema_version: int
    run_nonce: str
    entry_point_name: str
    adapter_api_version: int
    package_version: str
    deployment_lock_digest: str
    wheel_digest: str
    installed_tree_digest: str
    guest_image_ref: str
    guest_image_digest: str
    repository: str
    issue: int
    role: str
    worktree_path: str
    worktree_identity: str
    private_profile_path: str
    command: tuple[str, ...]
    command_digest: str
    environment: StringPairs
    environment_digest: str
    prompt: str
    prompt_digest: str
    monotonic_deadline: float
    harness_id: str
    harness_version: str
    harness_asset: str
    harness_version_probe: tuple[str, ...]
    harness_version_output_pattern: str
    harness_config_overrides: tuple[tuple[str, str], ...]
    executable_platform: str
    executable_target: str
    executable_path: str
    executable_digest: str
    executable_file_identity: FileIdentity
    model: str
    session: str
    session_identity_digest: str
    relay_socket_guest_path: str
    relay_socket_host_binding: tuple[str, str]
    forwarder_executable_path: str
    forwarder_executable_digest: str
    forwarder_file_identity: FileIdentity
    guest_listener_address: str
    token_delivery: str
    policy: object
    policy_digest: str
    git_receipt: object
    git_receipt_digest: str
    lo_bringup: bool = True

    def __post_init__(self) -> None:  # noqa: C901 - one flat validation pass
        """Validate the accepted version-3 request."""
        _require_schema_version_v3(self.schema_version)
        _require_nonce(self.run_nonce, "run_nonce")
        _require_entry_point_name(self.entry_point_name)
        if not _is_exact_int(self.adapter_api_version) or self.adapter_api_version != 1:
            raise TypeError("adapter_api_version must be integer 1")
        _require_string(self.package_version, "package_version")
        for name in (
            "deployment_lock_digest",
            "wheel_digest",
            "installed_tree_digest",
            "guest_image_digest",
            "command_digest",
            "environment_digest",
            "prompt_digest",
            "executable_digest",
            "forwarder_executable_digest",
            "session_identity_digest",
            "policy_digest",
            "git_receipt_digest",
        ):
            _require_digest(getattr(self, name), name)
        _require_ref(self.guest_image_ref, "guest_image_ref")
        _require_string(self.repository, "repository")
        if not _is_exact_int(self.issue) or self.issue <= 0:
            raise TypeError("issue must be a positive integer")
        _require_string(self.role, "role")
        _require_absolute_path(self.worktree_path, "worktree_path")
        _require_absolute_path(self.worktree_identity, "worktree_identity")
        _require_absolute_path(self.private_profile_path, "private_profile_path")
        _require_string_tuple(self.command, "command")
        if not self.command:
            raise ValueError("command must not be empty")
        if canonical_sha256(self.command) != self.command_digest:
            raise ValueError("command_digest does not match command")
        _require_string_pairs(self.environment, "environment")
        if canonical_sha256(self.environment) != self.environment_digest:
            raise ValueError("environment_digest does not match environment")
        _require_string(self.prompt, "prompt", allow_empty=True)
        if canonical_sha256(self.prompt) != self.prompt_digest:
            raise ValueError("prompt_digest does not match prompt")
        if not _is_number(self.monotonic_deadline) or float(self.monotonic_deadline) <= 0:
            raise TypeError("monotonic_deadline must be a positive finite number")
        _require_harness_id(self.harness_id)
        _require_string(self.harness_version, "harness_version")
        _require_string(self.harness_asset, "harness_asset")
        _require_string_tuple(self.harness_version_probe, "harness_version_probe")
        if not self.harness_version_probe:
            raise ValueError("harness_version_probe must not be empty")
        _require_absolute_path(self.harness_version_probe[0], "harness_version_probe")
        _require_version_pattern(self.harness_version_output_pattern)
        _require_ordered_pairs(self.harness_config_overrides, "harness_config_overrides")
        if self.executable_platform != "linux":
            raise ValueError("executable_platform must be linux")
        if self.executable_target not in _ELF_E_MACHINE_BY_TARGET:
            raise ValueError("executable_target is not supported")
        _require_absolute_path(self.executable_path, "executable_path")
        if self.harness_version_probe[0] != self.executable_path:
            raise ValueError("harness_version_probe must start with executable_path")
        _require_file_identity(self.executable_file_identity, "executable_file_identity")
        _require_string(self.model, "model", allow_empty=True)
        _require_string(self.session, "session")
        identity = (
            self.repository,
            self.issue,
            self.role,
            self.worktree_identity,
            self.model,
            self.session,
        )
        if canonical_sha256(identity) != self.session_identity_digest:
            raise ValueError("session_identity_digest does not match the bound identity")
        _require_absolute_path(self.relay_socket_guest_path, "relay_socket_guest_path")
        _require_relay_socket_binding(self.relay_socket_host_binding, "relay_socket_host_binding")
        _require_absolute_path(self.forwarder_executable_path, "forwarder_executable_path")
        _require_file_identity(self.forwarder_file_identity, "forwarder_file_identity")
        _require_loopback_address(self.guest_listener_address, "guest_listener_address")
        _require_token_delivery(self.token_delivery, "token_delivery")
        _require_frozen_record(self.policy, "policy")
        if canonical_sha256(self.policy) != self.policy_digest:
            raise ValueError("policy_digest does not match policy")
        _require_frozen_record(self.git_receipt, "git_receipt")
        if canonical_sha256(self.git_receipt) != self.git_receipt_digest:
            raise ValueError("git_receipt_digest does not match git_receipt")
        if self.worktree_path != self.worktree_identity:
            raise ValueError("worktree_path must equal worktree_identity")
        if type(self.lo_bringup) is not bool:
            raise TypeError("lo_bringup must be a boolean")


__all__ = [
    "AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP",
    "AGENT_ISOLATION_API_VERSION",
    "AGENT_ISOLATION_STABLE_ERROR_CODES",
    "AGENT_ISOLATION_V3_SCHEMA_VERSION",
    "ISOLATION_RELAY_GUEST_LISTENER",
    "ISOLATION_RELAY_GUEST_SOCKET",
    "LINUX_ARM64_MUSL_TARGET",
    "LINUX_X86_64_MUSL_TARGET",
    "RELAY_TOKEN_DELIVERY",
    "REQUEST_SCHEMA_VERSIONS_ATTRIBUTE",
    "AgentIsolationError",
    "FileIdentity",
    "IsolationRequestV3",
    "NamedFileIdentities",
    "StringPairs",
    "adapter_accepts_request_schema",
    "canonical_bytes",
    "canonical_sha256",
    "new_run_nonce",
    "require_adapter_request_schema",
]
