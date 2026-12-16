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
from dataclasses import fields, is_dataclass
from typing import cast

# The entry-point group where isolation adapters register. Adapters publish
# their factory under this group; admission resolves the locked entry point.
# path-reference-exempt: entry-point group name, not a module path.
AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP = "hephaestus.agent_isolation_adapters"

# The adapter protocol API version. Locks bind this value. The version numbers
# the protocol shape, not the package identity.
AGENT_ISOLATION_API_VERSION = 1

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


__all__ = [
    "AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP",
    "AGENT_ISOLATION_API_VERSION",
    "LINUX_ARM64_MUSL_TARGET",
    "LINUX_X86_64_MUSL_TARGET",
    "FileIdentity",
    "NamedFileIdentities",
    "StringPairs",
    "canonical_bytes",
    "canonical_sha256",
    "new_run_nonce",
]
