"""Behavior tests for the version-2 macOS Podman isolation contracts."""

from __future__ import annotations

import dataclasses
import importlib
from pathlib import Path
from typing import Any

import pytest


def _module() -> Any:
    return importlib.import_module("hephaestus.agents.codex_isolation")


def _digest(value: Any) -> str:
    return _module().canonical_sha256(value)


def _request_v2(tmp_path: Path, **changes: Any) -> Any:
    iso = _module()
    bindings = (
        "1" * 64,
        "2" * 64,
        "hephaestus-isolation-1111",
        "3" * 64,
        "4" * 64,
        "5" * 64,
        ("darwin", "arm64", "applehv"),
        (4, 8192, 20),
        str((tmp_path / "release" / "codex").resolve()),
        "8" * 64,
        ("https://provider.example.invalid/v1",),
        "6" * 64,
        "7" * 64,
    )
    command = ("codex", "exec", "--json", "bound prompt")
    environment = (("CODEX_HOME", str((tmp_path / "profile").resolve())), ("LANG", "C.UTF-8"))
    identity = (
        "HomericIntelligence/Hephaestus",
        3062,
        "implementer",
        str((tmp_path / "worktree").resolve()),
        "gpt-5.6-sol",
        "session-3062",
    )
    values: dict[str, Any] = {
        "schema_version": 2,
        "run_nonce": "a" * 64,
        "entry_point_name": "podman-applehv",
        "adapter_api_version": 1,
        "package_version": "1.0.0",
        "release_manifest_digest": bindings[0],
        "deployment_lock_digest": bindings[1],
        "machine_identity": bindings[2],
        "machine_image_digest": bindings[3],
        "oci_archive_digest": bindings[4],
        "relay_policy_digest": bindings[5],
        "supported_host": bindings[6],
        "resources": bindings[7],
        "codex_artifact_path": bindings[8],
        "codex_artifact_digest": bindings[9],
        "relay_endpoints": bindings[10],
        "wheel_digest": "6" * 64,
        "installed_tree_digest": "7" * 64,
        "binding_digest": _digest(bindings),
        "command": command,
        "command_digest": _digest(command),
        "environment": environment,
        "environment_digest": _digest(environment),
        "prompt": "Bound macOS issue prompt",
        "prompt_digest": _digest("Bound macOS issue prompt"),
        "worktree_path": str((tmp_path / "worktree").resolve()),
        "private_profile_path": str((tmp_path / "profile").resolve()),
        "repository": identity[0],
        "issue": identity[1],
        "role": identity[2],
        "worktree_identity": identity[3],
        "model": identity[4],
        "session": identity[5],
        "session_identity_digest": _digest(identity),
        "monotonic_deadline": 900.0,
    }
    values.update(changes)
    return iso.CodexIsolationRequestV2(**values)


def _prepared_v2(request: Any, **changes: Any) -> Any:
    iso = _module()
    values: dict[str, Any] = {
        "schema_version": 2,
        "request_nonce": request.run_nonce,
        "request_digest": _digest(request),
        "machine_identity": request.machine_identity,
        "machine_image_digest": request.machine_image_digest,
        "oci_archive_digest": request.oci_archive_digest,
        "guest_boot_nonce": "b" * 64,
        "adapter_package_digest": request.wheel_digest,
        "invocation_token": "c" * 64,
        "preparation_deadline": 30.0,
    }
    values.update(changes)
    return iso.CodexIsolationPreparedV2(**values)


def _inventories() -> tuple[Any, Any]:
    iso = _module()
    return (
        iso.CodexDescendantInventoryV1(
            schema_version=1,
            sequence=0,
            monotonic_timestamp=1.0,
            complete=True,
            descendants=(),
            cgroup_populated=False,
        ),
        iso.CodexDescendantInventoryV1(
            schema_version=1,
            sequence=1,
            monotonic_timestamp=2.0,
            complete=True,
            descendants=(),
            cgroup_populated=False,
        ),
    )


def _result_v2(request: Any, prepared: Any, **changes: Any) -> Any:
    iso = _module()
    values: dict[str, Any] = {
        "schema_version": 2,
        "adapter_identity": request.entry_point_name,
        "adapter_version": request.package_version,
        "request_nonce": request.run_nonce,
        "request_digest": _digest(request),
        "prepared_record_digest": _digest(prepared),
        "release_manifest_digest": request.release_manifest_digest,
        "deployment_lock_digest": request.deployment_lock_digest,
        "machine_identity": request.machine_identity,
        "relay_policy_digest": request.relay_policy_digest,
        "exit_status": 0,
        "output": "completed",
        "error_code": None,
        "policy_digest": request.binding_digest,
        "executable_digest": request.codex_artifact_digest,
        "term_sent": False,
        "term_timestamp": 0.0,
        "kill_sent": False,
        "kill_timestamp": 0.0,
        "pipes_closed": True,
        "pipe_close_timestamp": 0.0,
        "inventories": _inventories(),
    }
    values.update(changes)
    return iso.CodexIsolationResultV2(**values)


def test_v2_request_accepts_exact_darwin_applehv_bindings(tmp_path: Path) -> None:
    """The accepted request binds all macOS V2 release objects."""
    request = _request_v2(tmp_path)

    assert request.schema_version == 2
    assert request.supported_host == ("darwin", "arm64", "applehv")
    assert request.resources == (4, 8192, 20)
    assert not hasattr(request, "credential")
    assert not hasattr(request, "auth_token")
    assert request.codex_artifact_digest == "8" * 64
    assert request.relay_endpoints == ("https://provider.example.invalid/v1",)


@pytest.mark.parametrize("schema_version", [1, 3, "2", True])
def test_v2_request_rejects_a_wrong_schema_version(tmp_path: Path, schema_version: Any) -> None:
    """Only the exact version-2 schema is accepted."""
    with pytest.raises((TypeError, ValueError)):
        _request_v2(tmp_path, schema_version=schema_version)


@pytest.mark.parametrize(
    "supported_host",
    [("linux", "arm64", "applehv"), ("darwin", "x86_64", "applehv"), ("darwin", "arm64", "wsl")],
)
def test_v2_request_rejects_a_wrong_supported_host(
    tmp_path: Path, supported_host: tuple[str, str, str]
) -> None:
    """Only the darwin/arm64/applehv host tuple is accepted."""
    with pytest.raises(ValueError, match="supported_host"):
        _request_v2(tmp_path, supported_host=supported_host)


@pytest.mark.parametrize(
    "resources",
    [(0, 8192, 20), (4, 512, 20), (4, 8192, 0), (4, 8192), (4, 8192, 20, 1), (4.0, 8192, 20)],
)
def test_v2_request_rejects_invalid_resources(tmp_path: Path, resources: Any) -> None:
    """Resources must be three bounded integers."""
    with pytest.raises((TypeError, ValueError), match="resources"):
        _request_v2(tmp_path, resources=resources)


@pytest.mark.parametrize(
    "field",
    [
        "release_manifest_digest",
        "deployment_lock_digest",
        "machine_identity",
        "machine_image_digest",
        "oci_archive_digest",
        "relay_policy_digest",
        "codex_artifact_digest",
        "wheel_digest",
        "installed_tree_digest",
    ],
)
def test_v2_request_rejects_a_one_byte_binding_change(tmp_path: Path, field: str) -> None:
    """A one-byte change to any binding fails without a fresh binding digest."""
    request = _request_v2(tmp_path)
    changed = "0" + request.__getattribute__(field)[1:]
    with pytest.raises(ValueError, match="binding_digest"):
        dataclasses.replace(request, **{field: changed})


def test_v2_request_rejects_a_noncanonical_path(tmp_path: Path) -> None:
    """A relative or unresolved path fails before the request is built."""
    with pytest.raises(ValueError, match="worktree_path"):
        _request_v2(tmp_path, worktree_path="worktree/../worktree")


def test_v2_prepared_binds_the_request_and_rejects_a_changed_binding(tmp_path: Path) -> None:
    """A prepared record cannot change the machine or request identity."""
    iso = _module()
    request = _request_v2(tmp_path)
    prepared = _prepared_v2(request)
    iso.validate_prepared_v2(request, prepared)

    changed = dataclasses.replace(prepared, machine_identity="hephaestus-isolation-2222")
    with pytest.raises(iso.CodexIsolationError, match="codex_adapter_request_mismatch"):
        iso.validate_prepared_v2(request, changed)


def test_v2_result_binds_request_and_prepared_and_rejects_a_changed_binding(
    tmp_path: Path,
) -> None:
    """A result cannot change the release, deployment, or relay bindings."""
    iso = _module()
    request = _request_v2(tmp_path)
    prepared = _prepared_v2(request)
    result = _result_v2(request, prepared)
    iso.validate_result_v2(request, prepared, result)

    changed = dataclasses.replace(result, relay_policy_digest="9" * 64)
    with pytest.raises(iso.CodexIsolationError, match="codex_adapter_request_mismatch"):
        iso.validate_result_v2(request, prepared, changed)
    wrong_executable = dataclasses.replace(result, executable_digest=request.wheel_digest)
    with pytest.raises(iso.CodexIsolationError, match="codex_adapter_request_mismatch"):
        iso.validate_result_v2(request, prepared, wrong_executable)


def test_v2_result_requires_two_complete_empty_inventories(tmp_path: Path) -> None:
    """The version-2 evidence requires two complete descendant-free inventories."""
    iso = _module()
    request = _request_v2(tmp_path)
    prepared = _prepared_v2(request)
    missing = dataclasses.replace(_result_v2(request, prepared), inventories=())
    with pytest.raises(iso.CodexIsolationError, match="codex_adapter_result_invalid"):
        iso.validate_result_v2(request, prepared, missing)
    populated = dataclasses.replace(
        _result_v2(request, prepared),
        inventories=(
            iso.CodexDescendantInventoryV1(
                schema_version=1,
                sequence=0,
                monotonic_timestamp=1.0,
                complete=True,
                descendants=(42,),
                cgroup_populated=True,
            ),
            _inventories()[1],
        ),
    )
    with pytest.raises(iso.CodexIsolationError, match="codex_adapter_descendants_remain"):
        iso.validate_result_v2(request, prepared, populated)


def test_v2_result_requires_closed_pipes(tmp_path: Path) -> None:
    """The version-2 evidence requires closed output pipes."""
    iso = _module()
    request = _request_v2(tmp_path)
    prepared = _prepared_v2(request)
    result = dataclasses.replace(_result_v2(request, prepared), pipes_closed=False)
    with pytest.raises(iso.CodexIsolationError, match="codex_adapter_pipe_cleanup_failed"):
        iso.validate_result_v2(request, prepared, result)


def test_v1_contracts_stay_at_schema_version_one(tmp_path: Path) -> None:
    """The retained V1 request, prepared, and result contracts are unchanged."""
    iso = _module()
    test_module = importlib.import_module("tests.unit.agents.test_codex_isolation")
    request = test_module._request(tmp_path)

    assert request.schema_version == 1
    assert request.executable_platform == "linux"
    assert iso.CodexIsolationRequestV1.__name__ == "CodexIsolationRequestV1"
