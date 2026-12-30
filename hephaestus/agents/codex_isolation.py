"""Define the fail-closed Codex isolation-adapter protocol.

This module is the Codex protocol layer of the isolation contract. It holds
the Codex release parsing, the versioned request, prepared, and result
schemas, the stable error taxonomy, and the guest executable staging. The
harness-agnostic primitives live in ``hephaestus.agents.agent_isolation``;
this module imports them and re-exports the historical public surface.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Never, Protocol, cast

from hephaestus.agents.agent_isolation import (
    _ELF_E_MACHINE_BY_TARGET,
    _ENTRY_POINT_RE,
    _EXECUTABLE_COPY_CHUNK_SIZE,
    AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP,
    AGENT_ISOLATION_API_VERSION,
    AGENT_ISOLATION_STABLE_ERROR_CODES,
    AGENT_ISOLATION_V3_SCHEMA_VERSION,
    ISOLATION_RELAY_GUEST_LISTENER,
    ISOLATION_RELAY_GUEST_SOCKET,
    LINUX_ARM64_MUSL_TARGET,
    LINUX_X86_64_MUSL_TARGET,
    RELAY_TOKEN_DELIVERY,
    REQUEST_SCHEMA_VERSIONS_ATTRIBUTE,
    AgentIsolationError,
    FileIdentity,
    IsolationRequestV3,
    NamedFileIdentities,
    StringPairs,
    _is_exact_int,
    _is_number,
    _require_absolute_path,
    _require_digest,
    _require_file_identity,
    _require_named_identities,
    _require_nonce,
    _require_path_tuple,
    _require_schema_version,
    _require_string,
    _require_string_pairs,
    _require_string_tuple,
    adapter_accepts_request_schema,
    canonical_bytes,
    canonical_sha256,
    new_run_nonce,
    require_adapter_request_schema,
)

# Compatibility aliases: the historical Codex-era constant names keep their
# public surface. The entry-point group value is the neutral contract value;
# the old Codex-named group string is retired with the adapter rename.
CODEX_ISOLATION_ADAPTER_ENTRY_POINT_GROUP = AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
CODEX_ISOLATION_API_VERSION = AGENT_ISOLATION_API_VERSION
CODEX_LINUX_TARGET = LINUX_ARM64_MUSL_TARGET
CODEX_LINUX_X86_64_TARGET = LINUX_X86_64_MUSL_TARGET

STABLE_ERROR_CODES = frozenset(
    {
        "codex_adapter_not_selected",
        "codex_adapter_not_installed",
        "codex_adapter_ambiguous",
        "codex_adapter_initialization_failed",
        "codex_adapter_protocol_mismatch",
        "codex_adapter_request_mismatch",
        "codex_adapter_launch_failed",
        "codex_adapter_timeout",
        "codex_adapter_pipe_cleanup_failed",
        "codex_adapter_inventory_uncertain",
        "codex_adapter_descendants_remain",
        "codex_adapter_result_invalid",
    }
)

# The stable error codes above keep their historical codex_adapter_* values.
# They are operator-visible contract values and are not renamed by the
# harness-neutralization change.

_NUM = r"(0|[1-9][0-9]{0,8})"
_RELEASE_TAG_RE = re.compile(rf"rust-v{_NUM}\.{_NUM}\.{_NUM}\Z")
_VERSION_OUTPUT_RE = re.compile(
    rf"codex-cli {_NUM}\.{_NUM}\.{_NUM}(?:-[A-Za-z0-9][A-Za-z0-9._-]*)?\Z"
)
# The exact version-output pattern the Codex parser fullmatches. A V3 request
# carries this pattern so the adapter can validate the prepared version line
# without a Codex parser import on the neutral path.
CODEX_VERSION_OUTPUT_PATTERN = _VERSION_OUTPUT_RE.pattern
CODEX_VERSION_PROBE_ARGS: tuple[str, ...] = ("--version",)


def codex_version_probe(executable_path: str) -> tuple[str, ...]:
    """Return the fixed Codex version probe argv for one executable path."""
    return (executable_path, *CODEX_VERSION_PROBE_ARGS)


def _parse_version(text: str, pattern: re.Pattern[str]) -> tuple[int, int, int] | None:
    match = pattern.fullmatch(text)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def parse_release_tag(tag: str) -> tuple[int, int, int] | None:
    """Return the release tuple for one ``rust-vX.Y.Z`` tag, or None when invalid."""
    return _parse_version(tag, _RELEASE_TAG_RE)


def parse_version_output(output: str) -> tuple[int, int, int] | None:
    """Return the release tuple for one ``codex-cli X.Y.Z[-suffix]`` --version line."""
    return _parse_version(output, _VERSION_OUTPUT_RE)


def is_supported_codex_version_output(output: str) -> bool:
    """Return whether *output* is a valid ``codex-cli X.Y.Z[-suffix]`` --version line."""
    return parse_version_output(output) is not None


class CodexIsolationError(RuntimeError):
    """Report one stable, non-transient isolation failure."""

    def __init__(self, code: str) -> None:
        """Initialize the error with one stable code."""
        if code not in STABLE_ERROR_CODES:
            raise ValueError("The Codex isolation error code is not valid")
        self.code = code
        self.transient = False
        super().__init__(code)


class _CodexPrepareCleanupError(RuntimeError):
    """Carry one host-only cleanup action for an unpublishable prepare result."""

    def __init__(self, cleanup: Callable[[], None]) -> None:
        """Store one cleanup action that a host can claim one time."""
        self._cleanup = cleanup
        self._claimed = False
        self._lock = threading.Lock()
        super().__init__("The prepared guest needs opaque cleanup")

    def claim_cleanup(self) -> Callable[[], None] | None:
        """Return the cleanup action one time."""
        with self._lock:
            if self._claimed:
                return None
            self._claimed = True
            return self._cleanup


def _fail(code: str) -> Never:
    raise CodexIsolationError(code)


@dataclass(frozen=True, slots=True)
class CodexExecutionPolicyV1:
    """Bind the version-1 operating-system execution policy."""

    schema_version: int
    read_only_mounts: tuple[str, ...]
    read_write_mounts: tuple[str, ...]
    protected_overlay_mounts: tuple[str, ...]
    provider_relay: str
    command_network: str
    max_output_bytes: int
    term_grace_seconds: float
    kill_grace_seconds: float
    pipe_close_grace_seconds: float
    inventory_quiescence_seconds: float
    total_deadline: float

    def __post_init__(self) -> None:
        """Validate the exact policy fields."""
        _require_schema_version(self.schema_version)
        _require_path_tuple(self.read_only_mounts, "read_only_mounts")
        _require_path_tuple(self.read_write_mounts, "read_write_mounts")
        _require_path_tuple(self.protected_overlay_mounts, "protected_overlay_mounts")
        _require_string(self.provider_relay, "provider_relay")
        if self.command_network != "deny":
            raise ValueError("command_network must deny access")
        if not _is_exact_int(self.max_output_bytes) or self.max_output_bytes <= 0:
            raise TypeError("max_output_bytes must be a positive integer")
        for name in (
            "term_grace_seconds",
            "kill_grace_seconds",
            "pipe_close_grace_seconds",
            "inventory_quiescence_seconds",
            "total_deadline",
        ):
            value = getattr(self, name)
            if not _is_number(value) or float(value) <= 0:
                raise TypeError(f"{name} must be a positive finite number")


@dataclass(frozen=True, slots=True)
class CodexGitReceiptV1:
    """Bind the version-1 Git paths, identities, digests, and policy grants."""

    schema_version: int
    canonical_worktree: str
    git_dir: str
    common_dir: str
    index: str
    repository_config: str
    worktree_config: str
    fixed_environment: StringPairs
    protected_paths: tuple[str, ...]
    read_only_paths: tuple[str, ...]
    read_write_paths: tuple[str, ...]
    identities: NamedFileIdentities
    digests: StringPairs

    def __post_init__(self) -> None:
        """Validate the exact Git receipt fields."""
        _require_schema_version(self.schema_version)
        for name in (
            "canonical_worktree",
            "git_dir",
            "common_dir",
            "index",
            "repository_config",
            "worktree_config",
        ):
            _require_absolute_path(getattr(self, name), name)
        _require_string_pairs(self.fixed_environment, "fixed_environment")
        fixed = dict(self.fixed_environment)
        expected = {
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_DIR": self.git_dir,
            "GIT_INDEX_FILE": self.index,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_WORK_TREE": self.canonical_worktree,
        }
        if fixed != expected:
            raise ValueError("fixed_environment must contain the exact Git isolation map")
        _require_path_tuple(self.protected_paths, "protected_paths")
        _require_path_tuple(self.read_only_paths, "read_only_paths")
        _require_path_tuple(self.read_write_paths, "read_write_paths")
        _require_named_identities(self.identities, "identities")
        _require_string_pairs(self.digests, "digests", digests=True)


@dataclass(frozen=True, slots=True)
class CodexIsolationRequestV1:
    """Bind the accepted version-1 request field set."""

    schema_version: int
    run_nonce: str
    entry_point_name: str
    adapter_api_version: int
    package_version: str
    deployment_lock_digest: str
    wheel_digest: str
    installed_tree_digest: str
    command: tuple[str, ...]
    command_digest: str
    executable_platform: str
    executable_target: str
    executable_release: str
    executable_asset_name: str
    executable_path: str
    executable_digest: str
    executable_file_identity: FileIdentity
    guest_image_digest: str
    environment: StringPairs
    environment_digest: str
    prompt: str
    prompt_digest: str
    worktree_path: str
    private_profile_path: str
    policy: CodexExecutionPolicyV1
    policy_digest: str
    git_receipt: CodexGitReceiptV1
    git_receipt_digest: str
    repository: str
    issue: int
    role: str
    worktree_identity: str
    model: str
    session: str
    session_identity_digest: str
    monotonic_deadline: float

    def __post_init__(self) -> None:  # noqa: C901
        """Validate the accepted version-1 request."""
        _require_schema_version(self.schema_version)
        _require_nonce(self.run_nonce, "run_nonce")
        _require_entry_point_name(self.entry_point_name)
        if not _is_exact_int(self.adapter_api_version) or self.adapter_api_version != 1:
            raise TypeError("adapter_api_version must be integer 1")
        _require_string(self.package_version, "package_version")
        for name in (
            "deployment_lock_digest",
            "wheel_digest",
            "installed_tree_digest",
            "command_digest",
            "executable_digest",
            "guest_image_digest",
            "environment_digest",
            "prompt_digest",
            "policy_digest",
            "git_receipt_digest",
            "session_identity_digest",
        ):
            _require_digest(getattr(self, name), name)
        _require_string_tuple(self.command, "command")
        if not self.command:
            raise ValueError("command must not be empty")
        if canonical_sha256(self.command) != self.command_digest:
            raise ValueError("command_digest does not match command")
        if self.executable_platform != "linux":
            raise ValueError("executable_platform must be linux")
        if self.executable_target not in _ELF_E_MACHINE_BY_TARGET:
            raise ValueError("executable_target is not supported")
        if (
            parse_release_tag(self.executable_release) is None
            and parse_version_output(self.executable_release) is None
        ):
            raise ValueError("executable_release is not supported")
        if self.executable_asset_name not in {
            f"codex-{self.executable_target}.zst",
            f"codex-{self.executable_target}",
        }:
            raise ValueError("executable_asset_name is not supported")
        _require_absolute_path(self.executable_path, "executable_path")
        _require_file_identity(self.executable_file_identity, "executable_file_identity")
        _require_string_pairs(self.environment, "environment")
        if canonical_sha256(self.environment) != self.environment_digest:
            raise ValueError("environment_digest does not match environment")
        _require_string(self.prompt, "prompt", allow_empty=True)
        if canonical_sha256(self.prompt) != self.prompt_digest:
            raise ValueError("prompt_digest does not match prompt")
        _require_absolute_path(self.worktree_path, "worktree_path")
        _require_absolute_path(self.private_profile_path, "private_profile_path")
        if type(self.policy) is not CodexExecutionPolicyV1:
            raise TypeError("policy must be CodexExecutionPolicyV1")
        if canonical_sha256(self.policy) != self.policy_digest:
            raise ValueError("policy_digest does not match policy")
        if type(self.git_receipt) is not CodexGitReceiptV1:
            raise TypeError("git_receipt must be CodexGitReceiptV1")
        if canonical_sha256(self.git_receipt) != self.git_receipt_digest:
            raise ValueError("git_receipt_digest does not match git_receipt")
        environment = dict(self.environment)
        if any(
            environment.get(name) != value for name, value in self.git_receipt.fixed_environment
        ):
            raise ValueError("environment does not match git_receipt fixed_environment")
        if not (
            self.worktree_path == self.worktree_identity == self.git_receipt.canonical_worktree
        ):
            raise ValueError("worktree paths do not match the Git receipt")
        if set(self.policy.protected_overlay_mounts) != set(self.git_receipt.protected_paths):
            raise ValueError("protected mounts do not match the Git receipt")
        if not set(self.git_receipt.read_only_paths).issubset(self.policy.read_only_mounts):
            raise ValueError("read-only mounts do not contain the Git receipt paths")
        policy_paths = set(self.policy.read_only_mounts) | set(self.policy.read_write_mounts)
        if not set(self.git_receipt.read_write_paths).issubset(policy_paths):
            raise ValueError("policy mounts do not contain the Git receipt writable paths")
        if any(
            path not in self.git_receipt.read_write_paths and path != self.private_profile_path
            for path in self.policy.read_write_mounts
        ):
            raise ValueError("writable mounts exceed the Git receipt and private profile")
        _require_string(self.repository, "repository")
        if not _is_exact_int(self.issue) or self.issue <= 0:
            raise TypeError("issue must be a positive integer")
        if self.role != "implementer":
            raise ValueError("role must be implementer")
        _require_absolute_path(self.worktree_identity, "worktree_identity")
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
        if not _is_number(self.monotonic_deadline) or float(self.monotonic_deadline) <= 0:
            raise TypeError("monotonic_deadline must be a positive finite number")


@dataclass(frozen=True, slots=True)
class CodexIsolationPreparedV1:
    """Describe the accepted version-1 prepared field set."""

    schema_version: int
    request_nonce: str
    request_digest: str
    guest_boot_nonce: str
    guest_image_digest: str
    adapter_package_digest: str
    executable_digest: str
    elf_platform: str
    elf_target: str
    version_output: str
    guest_file_identity: FileIdentity
    invocation_token: str
    preparation_deadline: float

    def __post_init__(self) -> None:
        """Validate the accepted version-1 prepared result."""
        _require_schema_version(self.schema_version)
        _require_nonce(self.request_nonce, "request_nonce")
        _require_digest(self.request_digest, "request_digest")
        _require_nonce(self.guest_boot_nonce, "guest_boot_nonce")
        for name in ("guest_image_digest", "adapter_package_digest", "executable_digest"):
            _require_digest(getattr(self, name), name)
        if self.elf_platform != "linux" or self.elf_target not in _ELF_E_MACHINE_BY_TARGET:
            raise ValueError("The prepared ELF identity is not supported")
        if parse_version_output(self.version_output) is None:
            raise ValueError("The prepared Codex version is not supported")
        _require_file_identity(self.guest_file_identity, "guest_file_identity")
        _require_nonce(self.invocation_token, "invocation_token")
        if not _is_number(self.preparation_deadline) or float(self.preparation_deadline) <= 0:
            raise TypeError("preparation_deadline must be a positive finite number")


@dataclass(frozen=True, slots=True)
class CodexIsolationResultV1:
    """Describe the accepted version-1 result field set."""

    schema_version: int
    adapter_identity: str
    adapter_version: str
    request_nonce: str
    request_digest: str
    guest_boot_nonce: str
    prepared_record_digest: str
    exit_status: int
    output: str
    error_code: str | None
    term_sent: bool
    term_timestamp: float
    kill_sent: bool
    kill_timestamp: float
    pipes_closed: bool
    pipe_close_timestamp: float
    inventories: tuple[CodexDescendantInventoryV1, ...]
    policy_digest: str
    executable_digest: str
    git_receipt_digest: str
    session_identity_digest: str

    def __post_init__(self) -> None:
        """Validate the accepted version-1 final result."""
        _require_schema_version(self.schema_version)
        _require_string(self.adapter_identity, "adapter_identity")
        _require_string(self.adapter_version, "adapter_version")
        _require_nonce(self.request_nonce, "request_nonce")
        _require_nonce(self.guest_boot_nonce, "guest_boot_nonce")
        for name in (
            "request_digest",
            "prepared_record_digest",
            "policy_digest",
            "executable_digest",
            "git_receipt_digest",
            "session_identity_digest",
        ):
            _require_digest(getattr(self, name), name)
        if not _is_exact_int(self.exit_status) or not -255 <= self.exit_status <= 255:
            raise TypeError("exit_status must be a bounded integer")
        _require_string(self.output, "output", allow_empty=True)
        if self.error_code is not None and self.error_code not in STABLE_ERROR_CODES:
            raise ValueError("error_code is not a stable code")
        for name in ("term_sent", "kill_sent", "pipes_closed"):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"{name} must be Boolean")
        for name in ("term_timestamp", "kill_timestamp", "pipe_close_timestamp"):
            value = getattr(self, name)
            if not _is_number(value) or float(value) < 0:
                raise TypeError(f"{name} must be a nonnegative finite number")
        if not self.term_timestamp <= self.kill_timestamp <= self.pipe_close_timestamp:
            raise ValueError("Cleanup timestamps must be ordered")
        if type(self.inventories) is not tuple or any(
            type(item) is not CodexDescendantInventoryV1 for item in self.inventories
        ):
            raise TypeError("inventories must contain frozen version-1 records")


class CodexIsolationAdapterV1(Protocol):
    """Supply the accepted version-1 adapter lifecycle."""

    def prepare(
        self, request: CodexIsolationRequestV1 | IsolationRequestV3
    ) -> CodexIsolationPreparedV1:
        """Prepare one credential-free guest."""

    def invoke(self, prepared: CodexIsolationPreparedV1, auth_path: str) -> CodexIsolationResultV1:
        """Invoke Codex in the prepared guest."""

    def destroy(self, prepared: CodexIsolationPreparedV1) -> None:
        """Destroy one prepared guest and confirm terminal cleanup."""


def validate_adapter(adapter: object) -> None:
    """Require the accepted version-1 lifecycle operations."""
    if any(not callable(getattr(adapter, name, None)) for name in ("prepare", "invoke", "destroy")):
        _fail("codex_adapter_protocol_mismatch")


@dataclass(frozen=True, slots=True)
class CodexDescendantInventoryV1:
    """Describe one ordered and complete descendant inventory."""

    schema_version: int
    sequence: int
    monotonic_timestamp: float
    complete: bool
    descendants: tuple[int, ...]
    cgroup_populated: bool

    def __post_init__(self) -> None:
        """Validate the exact descendant-inventory fields."""
        _require_schema_version(self.schema_version)
        if not _is_exact_int(self.sequence) or self.sequence < 0:
            raise TypeError("sequence must be a nonnegative integer")
        if not _is_number(self.monotonic_timestamp) or float(self.monotonic_timestamp) < 0:
            raise TypeError("monotonic_timestamp must be a nonnegative finite number")
        if type(self.complete) is not bool or type(self.cgroup_populated) is not bool:
            raise TypeError("Inventory state values must be Boolean")
        if type(self.descendants) is not tuple or any(
            not _is_exact_int(item) or item <= 0 for item in self.descendants
        ):
            raise TypeError("descendants must be an immutable process identifier tuple")
        if tuple(sorted(set(self.descendants))) != self.descendants:
            raise ValueError("descendants must be sorted and unique")
        if self.cgroup_populated != bool(self.descendants):
            raise ValueError("cgroup_populated does not match descendants")


def _require_entry_point_name(name: object) -> None:
    if type(name) is not str or _ENTRY_POINT_RE.fullmatch(name) is None:
        _fail("codex_adapter_not_selected")


def validate_prepared(
    request: CodexIsolationRequestV1,
    prepared: CodexIsolationPreparedV1,
) -> None:
    """Validate an accepted version-1 prepared record."""
    if (
        type(request) is not CodexIsolationRequestV1
        or type(prepared) is not CodexIsolationPreparedV1
    ):
        _fail("codex_adapter_protocol_mismatch")
    expected = (
        (prepared.request_nonce, request.run_nonce),
        (prepared.request_digest, canonical_sha256(request)),
        (prepared.guest_image_digest, request.guest_image_digest),
        (prepared.adapter_package_digest, request.installed_tree_digest),
        (prepared.executable_digest, request.executable_digest),
        (prepared.elf_platform, request.executable_platform),
        (prepared.elf_target, request.executable_target),
        (prepared.guest_file_identity, request.executable_file_identity),
    )
    if any(actual != required for actual, required in expected):
        _fail("codex_adapter_request_mismatch")
    if prepared.preparation_deadline > request.monotonic_deadline:
        _fail("codex_adapter_request_mismatch")


def _validate_inventories_v1(
    inventories: tuple[CodexDescendantInventoryV1, ...],
    quiescence: float,
) -> None:
    if len(inventories) < 2 or any(not item.complete for item in inventories):
        _fail("codex_adapter_inventory_uncertain")
    for previous, current in pairwise(inventories):
        if (
            current.sequence != previous.sequence + 1
            or current.monotonic_timestamp < previous.monotonic_timestamp
        ):
            _fail("codex_adapter_inventory_uncertain")
    final_two = inventories[-2:]
    if any(item.descendants or item.cgroup_populated for item in final_two):
        _fail("codex_adapter_descendants_remain")
    if final_two[1].monotonic_timestamp - final_two[0].monotonic_timestamp < quiescence:
        _fail("codex_adapter_inventory_uncertain")


def validate_result_evidence(  # noqa: C901 - preserve the accepted version-1 validator
    request: CodexIsolationRequestV1,
    prepared: CodexIsolationPreparedV1,
    result: CodexIsolationResultV1,
) -> None:
    """Validate isolation evidence before the host classifies provider failure."""
    if (
        type(request) is not CodexIsolationRequestV1
        or type(prepared) is not CodexIsolationPreparedV1
        or type(result) is not CodexIsolationResultV1
    ):
        _fail("codex_adapter_protocol_mismatch")
    expected = (
        (result.adapter_identity, request.entry_point_name),
        (result.adapter_version, request.package_version),
        (result.request_nonce, request.run_nonce),
        (result.request_digest, canonical_sha256(request)),
        (result.guest_boot_nonce, prepared.guest_boot_nonce),
        (result.prepared_record_digest, canonical_sha256(prepared)),
        (result.policy_digest, request.policy_digest),
        (result.executable_digest, request.executable_digest),
        (result.git_receipt_digest, request.git_receipt_digest),
        (result.session_identity_digest, request.session_identity_digest),
    )
    if any(actual != required for actual, required in expected):
        _fail("codex_adapter_request_mismatch")
    if len(result.output.encode("utf-8")) > request.policy.max_output_bytes:
        _fail("codex_adapter_result_invalid")
    if request.prompt and request.prompt in result.output:
        _fail("codex_adapter_result_invalid")
    if request.private_profile_path in result.output:
        _fail("codex_adapter_result_invalid")
    if not result.pipes_closed:
        _fail("codex_adapter_pipe_cleanup_failed")
    if result.kill_sent and not result.term_sent:
        _fail("codex_adapter_result_invalid")
    if result.kill_sent and (
        result.kill_timestamp - result.term_timestamp > request.policy.term_grace_seconds
    ):
        _fail("codex_adapter_timeout")
    if result.term_sent:
        cleanup_start = result.kill_timestamp if result.kill_sent else result.term_timestamp
        signal_grace = (
            request.policy.kill_grace_seconds
            if result.kill_sent
            else request.policy.term_grace_seconds
        )
        if (
            result.pipe_close_timestamp - cleanup_start
            > signal_grace + request.policy.pipe_close_grace_seconds
        ):
            _fail("codex_adapter_pipe_cleanup_failed")
    if result.pipe_close_timestamp > request.monotonic_deadline or any(
        item.monotonic_timestamp > request.monotonic_deadline for item in result.inventories
    ):
        _fail("codex_adapter_timeout")
    _validate_inventories_v1(result.inventories, request.policy.inventory_quiescence_seconds)
    if result.error_code is not None:
        _fail(result.error_code)


def validate_result(
    request: CodexIsolationRequestV1,
    prepared: CodexIsolationPreparedV1,
    result: CodexIsolationResultV1,
) -> None:
    """Require complete isolation evidence and a successful provider exit."""
    validate_result_evidence(request, prepared, result)
    if result.exit_status != 0:
        _fail("codex_adapter_result_invalid")


# The version-2 contracts bind one darwin/arm64 AppleHV Podman deployment.
# They carry no credential field: temporary authentication stays in the relay.
CODEX_MACOS_V2_HOST: tuple[str, str, str] = ("darwin", "arm64", "applehv")
CODEX_MACOS_V2_OUTPUT_MAX_BYTES = 256 * 1024
_CODEX_MACOS_V2_RESOURCE_BOUNDS: tuple[tuple[int, int], ...] = (
    (1, 64),
    (1024, 262144),
    (1, 4096),
)


def _require_schema_version_v2(value: object) -> None:
    if not _is_exact_int(value) or value != 2:
        raise TypeError("schema_version must be integer 2")


def _require_supported_host_v2(value: object) -> None:
    if type(value) is not tuple or value != CODEX_MACOS_V2_HOST:
        raise ValueError("supported_host must be (darwin, arm64, applehv)")


def _require_resources_v2(value: object) -> None:
    if type(value) is not tuple or len(value) != len(_CODEX_MACOS_V2_RESOURCE_BOUNDS):
        raise TypeError("resources must be an immutable triple")
    for item, (low, high) in zip(
        cast(tuple[object, ...], value), _CODEX_MACOS_V2_RESOURCE_BOUNDS, strict=True
    ):
        if not _is_exact_int(item) or not low <= cast(int, item) <= high:
            raise ValueError("resources are out of range")


def _require_relay_endpoints_v2(value: object) -> None:
    if type(value) is not tuple or not 1 <= len(value) <= 16:
        raise ValueError("relay_endpoints must contain 1 to 16 endpoints")
    for endpoint in cast(tuple[object, ...], value):
        if (
            not isinstance(endpoint, str)
            or len(endpoint.encode("utf-8")) > 256
            or re.fullmatch(
                r"https://[A-Za-z0-9.-]+(?::[1-9][0-9]{0,4})?(?:/[^\s]*)?",
                endpoint,
            )
            is None
            or "placeholder" in endpoint.casefold()
        ):
            raise ValueError("relay_endpoints must contain bounded HTTPS endpoints")


@dataclass(frozen=True, slots=True)
class CodexIsolationRequestV2:
    """Bind the accepted version-2 macOS Podman request field set."""

    schema_version: int
    run_nonce: str
    entry_point_name: str
    adapter_api_version: int
    package_version: str
    release_manifest_digest: str
    deployment_lock_digest: str
    machine_identity: str
    machine_image_digest: str
    oci_archive_digest: str
    relay_policy_digest: str
    supported_host: tuple[str, str, str]
    resources: tuple[int, int, int]
    codex_artifact_path: str
    codex_artifact_digest: str
    relay_endpoints: tuple[str, ...]
    wheel_digest: str
    installed_tree_digest: str
    binding_digest: str
    command: tuple[str, ...]
    command_digest: str
    environment: StringPairs
    environment_digest: str
    prompt: str
    prompt_digest: str
    worktree_path: str
    private_profile_path: str
    repository: str
    issue: int
    role: str
    worktree_identity: str
    model: str
    session: str
    session_identity_digest: str
    monotonic_deadline: float

    def __post_init__(self) -> None:
        """Validate the accepted version-2 request."""
        _require_schema_version_v2(self.schema_version)
        _require_nonce(self.run_nonce, "run_nonce")
        _require_entry_point_name(self.entry_point_name)
        if not _is_exact_int(self.adapter_api_version) or self.adapter_api_version != 1:
            raise TypeError("adapter_api_version must be integer 1")
        _require_string(self.package_version, "package_version")
        _require_string(self.machine_identity, "machine_identity")
        for name in (
            "release_manifest_digest",
            "deployment_lock_digest",
            "machine_image_digest",
            "oci_archive_digest",
            "relay_policy_digest",
            "codex_artifact_digest",
            "wheel_digest",
            "installed_tree_digest",
            "binding_digest",
            "command_digest",
            "environment_digest",
            "prompt_digest",
            "session_identity_digest",
        ):
            _require_digest(getattr(self, name), name)
        bindings = (
            self.release_manifest_digest,
            self.deployment_lock_digest,
            self.machine_identity,
            self.machine_image_digest,
            self.oci_archive_digest,
            self.relay_policy_digest,
            self.supported_host,
            self.resources,
            self.codex_artifact_path,
            self.codex_artifact_digest,
            self.relay_endpoints,
            self.wheel_digest,
            self.installed_tree_digest,
        )
        _require_supported_host_v2(self.supported_host)
        _require_resources_v2(self.resources)
        _require_absolute_path(self.codex_artifact_path, "codex_artifact_path")
        _require_relay_endpoints_v2(self.relay_endpoints)
        if canonical_sha256(bindings) != self.binding_digest:
            raise ValueError("binding_digest does not match the bound objects")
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
        _require_absolute_path(self.worktree_path, "worktree_path")
        _require_absolute_path(self.private_profile_path, "private_profile_path")
        _require_string(self.repository, "repository")
        if not _is_exact_int(self.issue) or self.issue <= 0:
            raise TypeError("issue must be a positive integer")
        if self.role != "implementer":
            raise ValueError("role must be implementer")
        _require_absolute_path(self.worktree_identity, "worktree_identity")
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
        if not _is_number(self.monotonic_deadline) or float(self.monotonic_deadline) <= 0:
            raise TypeError("monotonic_deadline must be a positive finite number")


@dataclass(frozen=True, slots=True)
class CodexIsolationPreparedV2:
    """Describe the accepted version-2 prepared record."""

    schema_version: int
    request_nonce: str
    request_digest: str
    machine_identity: str
    machine_image_digest: str
    oci_archive_digest: str
    guest_boot_nonce: str
    adapter_package_digest: str
    invocation_token: str
    preparation_deadline: float

    def __post_init__(self) -> None:
        """Validate the accepted version-2 prepared record."""
        _require_schema_version_v2(self.schema_version)
        _require_nonce(self.request_nonce, "request_nonce")
        _require_digest(self.request_digest, "request_digest")
        _require_string(self.machine_identity, "machine_identity")
        for name in ("machine_image_digest", "oci_archive_digest", "adapter_package_digest"):
            _require_digest(getattr(self, name), name)
        _require_nonce(self.guest_boot_nonce, "guest_boot_nonce")
        _require_nonce(self.invocation_token, "invocation_token")
        if not _is_number(self.preparation_deadline) or float(self.preparation_deadline) <= 0:
            raise TypeError("preparation_deadline must be a positive finite number")


@dataclass(frozen=True, slots=True)
class CodexIsolationResultV2:
    """Describe the accepted version-2 final result."""

    schema_version: int
    adapter_identity: str
    adapter_version: str
    request_nonce: str
    request_digest: str
    prepared_record_digest: str
    release_manifest_digest: str
    deployment_lock_digest: str
    machine_identity: str
    relay_policy_digest: str
    exit_status: int
    output: str
    error_code: str | None
    policy_digest: str
    executable_digest: str
    term_sent: bool
    term_timestamp: float
    kill_sent: bool
    kill_timestamp: float
    pipes_closed: bool
    pipe_close_timestamp: float
    inventories: tuple[CodexDescendantInventoryV1, ...]

    def __post_init__(self) -> None:
        """Validate the accepted version-2 final result."""
        _require_schema_version_v2(self.schema_version)
        _require_string(self.adapter_identity, "adapter_identity")
        _require_string(self.adapter_version, "adapter_version")
        _require_nonce(self.request_nonce, "request_nonce")
        _require_string(self.machine_identity, "machine_identity")
        for name in (
            "request_digest",
            "prepared_record_digest",
            "release_manifest_digest",
            "deployment_lock_digest",
            "relay_policy_digest",
            "policy_digest",
            "executable_digest",
        ):
            _require_digest(getattr(self, name), name)
        if not _is_exact_int(self.exit_status) or not -255 <= self.exit_status <= 255:
            raise TypeError("exit_status must be a bounded integer")
        _require_string(self.output, "output", allow_empty=True)
        if self.error_code is not None and self.error_code not in STABLE_ERROR_CODES:
            raise ValueError("error_code is not a stable code")
        for name in ("term_sent", "kill_sent", "pipes_closed"):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"{name} must be a Boolean")
        for name in ("term_timestamp", "kill_timestamp", "pipe_close_timestamp"):
            value = getattr(self, name)
            if not _is_number(value) or float(value) < 0:
                raise TypeError(f"{name} must be a nonnegative finite number")
        if type(self.inventories) is not tuple:
            raise TypeError("inventories must be an immutable tuple")
        if any(type(item) is not CodexDescendantInventoryV1 for item in self.inventories):
            raise TypeError("inventories must contain version-1 inventory records")


def validate_prepared_v2(
    request: CodexIsolationRequestV2,
    prepared: CodexIsolationPreparedV2,
) -> None:
    """Validate one accepted version-2 prepared record."""
    if (
        type(request) is not CodexIsolationRequestV2
        or type(prepared) is not CodexIsolationPreparedV2
    ):
        _fail("codex_adapter_protocol_mismatch")
    expected = (
        (prepared.request_nonce, request.run_nonce),
        (prepared.request_digest, canonical_sha256(request)),
        (prepared.machine_identity, request.machine_identity),
        (prepared.machine_image_digest, request.machine_image_digest),
        (prepared.oci_archive_digest, request.oci_archive_digest),
        (prepared.adapter_package_digest, request.wheel_digest),
    )
    if any(actual != required for actual, required in expected):
        _fail("codex_adapter_request_mismatch")
    if prepared.preparation_deadline > request.monotonic_deadline:
        _fail("codex_adapter_request_mismatch")


def validate_result_v2(
    request: CodexIsolationRequestV2,
    prepared: CodexIsolationPreparedV2,
    result: CodexIsolationResultV2,
) -> None:
    """Validate the version-2 evidence and require a successful provider exit."""
    if (
        type(request) is not CodexIsolationRequestV2
        or type(prepared) is not CodexIsolationPreparedV2
        or type(result) is not CodexIsolationResultV2
    ):
        _fail("codex_adapter_protocol_mismatch")
    expected = (
        (result.adapter_identity, request.entry_point_name),
        (result.adapter_version, request.package_version),
        (result.request_nonce, request.run_nonce),
        (result.request_digest, canonical_sha256(request)),
        (result.prepared_record_digest, canonical_sha256(prepared)),
        (result.release_manifest_digest, request.release_manifest_digest),
        (result.deployment_lock_digest, request.deployment_lock_digest),
        (result.machine_identity, request.machine_identity),
        (result.relay_policy_digest, request.relay_policy_digest),
        (result.policy_digest, request.binding_digest),
        (result.executable_digest, request.codex_artifact_digest),
    )
    if any(actual != required for actual, required in expected):
        _fail("codex_adapter_request_mismatch")
    if result.error_code is not None:
        _fail(result.error_code)
    if result.exit_status != 0:
        _fail("codex_adapter_result_invalid")
    if not result.pipes_closed:
        _fail("codex_adapter_pipe_cleanup_failed")
    if result.kill_sent and not result.term_sent:
        _fail("codex_adapter_result_invalid")
    if len(result.inventories) != 2:
        _fail("codex_adapter_result_invalid")
    if any(
        not item.complete or item.descendants or item.cgroup_populated
        for item in result.inventories
    ):
        _fail("codex_adapter_descendants_remain")


@dataclass(frozen=True, slots=True)
class StagedLinuxExecutable:
    """Describe descriptor-copied Linux executable bytes."""

    path: Path
    descriptor: int
    digest: str
    file_identity: FileIdentity


def _stream_descriptor(
    source_descriptor: int,
    *,
    destination_descriptor: int | None = None,
    max_bytes: int | None = None,
) -> str:
    os.lseek(source_descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = os.read(source_descriptor, _EXECUTABLE_COPY_CHUNK_SIZE)
        if not chunk:
            break
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            _fail("codex_adapter_protocol_mismatch")
        digest.update(chunk)
        if destination_descriptor is not None:
            view = memoryview(chunk)
            while view:
                written = os.write(destination_descriptor, view)
                if written <= 0:
                    _fail("codex_adapter_protocol_mismatch")
                view = view[written:]
    return digest.hexdigest()


def _validate_linux_elf(data: bytes, elf_e_machine: int) -> None:
    if len(data) < 64 or data[:4] != b"\x7fELF":
        _fail("codex_adapter_protocol_mismatch")
    if data[4] != 2 or data[5] != 1 or int.from_bytes(data[18:20], "little") != elf_e_machine:
        _fail("codex_adapter_protocol_mismatch")


def _identity(status: os.stat_result) -> FileIdentity:
    return (
        status.st_dev,
        status.st_ino,
        status.st_mode,
        status.st_uid,
        status.st_size,
        status.st_mtime_ns,
    )


def _open_staging_directory(root: Path, root_status: os.stat_result) -> int:
    descriptor = os.open(
        root,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        if _identity(os.fstat(descriptor)) != _identity(root_status):
            _fail("codex_adapter_protocol_mismatch")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_locked_source(source: Path) -> tuple[int, os.stat_result]:
    path_status = source.lstat()
    if not stat.S_ISREG(path_status.st_mode):
        _fail("codex_adapter_protocol_mismatch")
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        descriptor_status = os.fstat(descriptor)
        if not stat.S_ISREG(descriptor_status.st_mode) or _identity(descriptor_status) != _identity(
            path_status
        ):
            _fail("codex_adapter_protocol_mismatch")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, descriptor_status


def _remove_staged_destination(created: bool, directory_descriptor: int, name: str) -> None:
    if created and directory_descriptor >= 0:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=directory_descriptor)


def _staged_copy_matches(
    *,
    source_digest: str,
    staged_digest: str,
    written_status: os.stat_result,
    verified_status: os.stat_result,
    path_status: os.stat_result,
    root_status: os.stat_result,
    held_root_status: os.stat_result,
    current_root_status: os.stat_result,
) -> bool:
    return (
        staged_digest == source_digest
        and _identity(verified_status) == _identity(written_status)
        and _identity(path_status) == _identity(verified_status)
        and _identity(current_root_status) == _identity(held_root_status)
        and (
            current_root_status.st_dev,
            current_root_status.st_ino,
            current_root_status.st_mode,
            current_root_status.st_uid,
        )
        == (
            root_status.st_dev,
            root_status.st_ino,
            root_status.st_mode,
            root_status.st_uid,
        )
    )


def _stage_linux_executable(
    source_path: Path,
    job_root: Path,
    *,
    executable_target: str = CODEX_LINUX_TARGET,
) -> StagedLinuxExecutable:
    """Stage the admitted Linux ELF through held descriptors."""
    expected_e_machine = _ELF_E_MACHINE_BY_TARGET.get(executable_target)
    if expected_e_machine is None:
        _fail("codex_adapter_protocol_mismatch")
    source = Path(source_path)
    root = Path(job_root)
    root_status = root.lstat()
    if (
        not stat.S_ISDIR(root_status.st_mode)
        or root_status.st_uid != os.geteuid()
        or stat.S_IMODE(root_status.st_mode) & 0o077
    ):
        _fail("codex_adapter_protocol_mismatch")
    source_descriptor = -1
    destination_descriptor = -1
    directory_descriptor = -1
    verify_descriptor = -1
    destination_created = False
    destination = root / f"codex-{executable_target}"
    try:
        directory_descriptor = _open_staging_directory(root, root_status)
        source_descriptor, source_status = _open_locked_source(source)
        expected_size = source_status.st_size
        _validate_linux_elf(os.pread(source_descriptor, 64, 0), expected_e_machine)
        destination_descriptor = os.open(
            destination.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o500,
            dir_fd=directory_descriptor,
        )
        destination_created = True
        source_digest = _stream_descriptor(
            source_descriptor,
            destination_descriptor=destination_descriptor,
            max_bytes=expected_size,
        )
        current_source_status = source.lstat()
        if _identity(current_source_status) != _identity(source_status):
            _fail("codex_adapter_protocol_mismatch")
        os.fchmod(destination_descriptor, 0o500)
        os.fsync(destination_descriptor)
        os.fsync(directory_descriptor)
        written_status = os.fstat(destination_descriptor)
        verify_descriptor = os.open(
            destination.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=directory_descriptor,
        )
        verified_status = os.fstat(verify_descriptor)
        written_size = os.fstat(destination_descriptor).st_size
        destination_digest = _stream_descriptor(
            verify_descriptor,
            max_bytes=written_size,
        )
        current_destination_status = os.stat(
            destination.name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        held_root_status = os.fstat(directory_descriptor)
        current_root_status = root.lstat()
        if not _staged_copy_matches(
            source_digest=source_digest,
            staged_digest=destination_digest,
            written_status=written_status,
            verified_status=verified_status,
            path_status=current_destination_status,
            root_status=root_status,
            held_root_status=held_root_status,
            current_root_status=current_root_status,
        ):
            _fail("codex_adapter_protocol_mismatch")
        staged = StagedLinuxExecutable(
            destination,
            verify_descriptor,
            destination_digest,
            _identity(verified_status),
        )
        verify_descriptor = -1
        return staged
    except CodexIsolationError:
        _remove_staged_destination(
            destination_created,
            directory_descriptor,
            destination.name,
        )
        raise
    except OSError:
        _remove_staged_destination(
            destination_created,
            directory_descriptor,
            destination.name,
        )
        _fail("codex_adapter_protocol_mismatch")
    finally:
        for descriptor in (
            verify_descriptor,
            directory_descriptor,
            destination_descriptor,
            source_descriptor,
        ):
            if descriptor >= 0:
                os.close(descriptor)


def stage_linux_executable(
    source_path: Path,
    job_root: Path,
    *,
    executable_target: str = CODEX_LINUX_TARGET,
) -> StagedLinuxExecutable:
    """Stage the admitted Linux ELF through held descriptors.

    The stage authenticates structure (Linux ELF, no-follow, owner-only staging
    root) only. Authenticity of the bytes is the caller's responsibility: the
    caller must compare the staged digest with the deployment lock before launch.
    """
    return _stage_linux_executable(
        source_path,
        job_root,
        executable_target=executable_target,
    )


def close_staged_linux_executable(staged: StagedLinuxExecutable) -> None:
    """Close the held staged-executable descriptor."""
    try:
        os.close(staged.descriptor)
    except OSError:
        _fail("codex_adapter_protocol_mismatch")


# ---------------------------------------------------------------------------
# Version-3 harness binding (Codex).
# ---------------------------------------------------------------------------

CODEX_HARNESS_ID = "codex"
CODEX_V3_ROLES = frozenset({"implementer"})


def validate_codex_harness_binding(request: IsolationRequestV3) -> None:
    """Validate the Codex binding of a version-3 request.

    The binding checks the harness identity, the release asset name for the
    executable target, the release version, the role, the version probe, and
    the version output pattern. It raises AgentIsolationError with
    agent_isolation_harness_binding_invalid when any of them does not bind
    to the codex harness.
    """

    def _invalid() -> Never:
        raise AgentIsolationError("agent_isolation_harness_binding_invalid")

    if request.harness_id != CODEX_HARNESS_ID:
        _invalid()
    if request.harness_asset not in {
        f"codex-{request.executable_target}.zst",
        f"codex-{request.executable_target}",
    }:
        _invalid()
    if (
        parse_release_tag(request.harness_version) is None
        and parse_version_output(request.harness_version) is None
    ):
        _invalid()
    if request.role not in CODEX_V3_ROLES:
        _invalid()
    if request.harness_version_probe != codex_version_probe(request.executable_path):
        _invalid()
    if request.harness_version_output_pattern != CODEX_VERSION_OUTPUT_PATTERN:
        _invalid()


def validate_prepared_v3(
    request: IsolationRequestV3,
    prepared: CodexIsolationPreparedV1,
) -> None:
    """Validate one version-1 prepared record against a version-3 request."""
    if type(request) is not IsolationRequestV3 or type(prepared) is not CodexIsolationPreparedV1:
        _fail("codex_adapter_protocol_mismatch")
    if type(request.policy) is not CodexExecutionPolicyV1:
        _fail("codex_adapter_protocol_mismatch")
    # Only the fixed Codex pattern reaches the matcher: an unbound request
    # pattern (for example a pathological regex) is refused before evaluation.
    if request.harness_version_output_pattern != CODEX_VERSION_OUTPUT_PATTERN:
        _fail("codex_adapter_protocol_mismatch")
    expected = (
        (prepared.request_nonce, request.run_nonce),
        (prepared.request_digest, canonical_sha256(request)),
        (prepared.guest_image_digest, request.guest_image_digest),
        (prepared.adapter_package_digest, request.installed_tree_digest),
        (prepared.executable_digest, request.executable_digest),
        (prepared.elf_platform, request.executable_platform),
        (prepared.elf_target, request.executable_target),
        (prepared.guest_file_identity, request.executable_file_identity),
    )
    if any(actual != required for actual, required in expected):
        _fail("codex_adapter_request_mismatch")
    if prepared.preparation_deadline > request.monotonic_deadline:
        _fail("codex_adapter_request_mismatch")
    if re.fullmatch(CODEX_VERSION_OUTPUT_PATTERN, prepared.version_output) is None:
        _fail("codex_adapter_request_mismatch")


def validate_result_evidence_v3(  # noqa: C901 - preserve the accepted version-1 validator
    request: IsolationRequestV3,
    prepared: CodexIsolationPreparedV1,
    result: CodexIsolationResultV1,
) -> None:
    """Validate isolation evidence for a version-3 request."""
    if (
        type(request) is not IsolationRequestV3
        or type(prepared) is not CodexIsolationPreparedV1
        or type(result) is not CodexIsolationResultV1
    ):
        _fail("codex_adapter_protocol_mismatch")
    policy = request.policy
    if type(policy) is not CodexExecutionPolicyV1:
        _fail("codex_adapter_protocol_mismatch")
    expected = (
        (result.adapter_identity, request.entry_point_name),
        (result.adapter_version, request.package_version),
        (result.request_nonce, request.run_nonce),
        (result.request_digest, canonical_sha256(request)),
        (result.guest_boot_nonce, prepared.guest_boot_nonce),
        (result.prepared_record_digest, canonical_sha256(prepared)),
        (result.policy_digest, request.policy_digest),
        (result.executable_digest, request.executable_digest),
        (result.git_receipt_digest, request.git_receipt_digest),
        (result.session_identity_digest, request.session_identity_digest),
    )
    if any(actual != required for actual, required in expected):
        _fail("codex_adapter_request_mismatch")
    if len(result.output.encode("utf-8")) > policy.max_output_bytes:
        _fail("codex_adapter_result_invalid")
    if request.prompt and request.prompt in result.output:
        _fail("codex_adapter_result_invalid")
    if request.private_profile_path in result.output:
        _fail("codex_adapter_result_invalid")
    if not result.pipes_closed:
        _fail("codex_adapter_pipe_cleanup_failed")
    if result.kill_sent and not result.term_sent:
        _fail("codex_adapter_result_invalid")
    if result.kill_sent and (
        result.kill_timestamp - result.term_timestamp > policy.term_grace_seconds
    ):
        _fail("codex_adapter_timeout")
    if result.term_sent:
        cleanup_start = result.kill_timestamp if result.kill_sent else result.term_timestamp
        signal_grace = policy.kill_grace_seconds if result.kill_sent else policy.term_grace_seconds
        if (
            result.pipe_close_timestamp - cleanup_start
            > signal_grace + policy.pipe_close_grace_seconds
        ):
            _fail("codex_adapter_pipe_cleanup_failed")
    if result.pipe_close_timestamp > request.monotonic_deadline or any(
        item.monotonic_timestamp > request.monotonic_deadline for item in result.inventories
    ):
        _fail("codex_adapter_timeout")
    _validate_inventories_v1(result.inventories, policy.inventory_quiescence_seconds)
    if result.error_code is not None:
        _fail(result.error_code)


__all__ = [
    "AGENT_ISOLATION_STABLE_ERROR_CODES",
    "AGENT_ISOLATION_V3_SCHEMA_VERSION",
    "CODEX_HARNESS_ID",
    "CODEX_ISOLATION_ADAPTER_ENTRY_POINT_GROUP",
    "CODEX_ISOLATION_API_VERSION",
    "CODEX_LINUX_TARGET",
    "CODEX_LINUX_X86_64_TARGET",
    "CODEX_MACOS_V2_HOST",
    "CODEX_MACOS_V2_OUTPUT_MAX_BYTES",
    "CODEX_V3_ROLES",
    "CODEX_VERSION_OUTPUT_PATTERN",
    "CODEX_VERSION_PROBE_ARGS",
    "ISOLATION_RELAY_GUEST_LISTENER",
    "ISOLATION_RELAY_GUEST_SOCKET",
    "RELAY_TOKEN_DELIVERY",
    "REQUEST_SCHEMA_VERSIONS_ATTRIBUTE",
    "STABLE_ERROR_CODES",
    "AgentIsolationError",
    "CodexDescendantInventoryV1",
    "CodexExecutionPolicyV1",
    "CodexGitReceiptV1",
    "CodexIsolationAdapterV1",
    "CodexIsolationError",
    "CodexIsolationPreparedV1",
    "CodexIsolationPreparedV2",
    "CodexIsolationRequestV1",
    "CodexIsolationRequestV2",
    "CodexIsolationResultV1",
    "CodexIsolationResultV2",
    "IsolationRequestV3",
    "StagedLinuxExecutable",
    "adapter_accepts_request_schema",
    "canonical_bytes",
    "canonical_sha256",
    "close_staged_linux_executable",
    "codex_version_probe",
    "is_supported_codex_version_output",
    "new_run_nonce",
    "parse_release_tag",
    "parse_version_output",
    "require_adapter_request_schema",
    "stage_linux_executable",
    "validate_adapter",
    "validate_codex_harness_binding",
    "validate_prepared",
    "validate_prepared_v2",
    "validate_prepared_v3",
    "validate_result",
    "validate_result_evidence",
    "validate_result_evidence_v3",
    "validate_result_v2",
]
