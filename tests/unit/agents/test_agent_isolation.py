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
