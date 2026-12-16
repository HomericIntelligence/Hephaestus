"""Behavior tests for the self-contained Linux Podman Codex adapter."""

from __future__ import annotations

import subprocess
import time
from types import SimpleNamespace

import pytest
from agent_isolation_adapter import lifecycle as lifecycle_module
from agent_isolation_adapter.lifecycle import (
    AdapterError,
    PodmanIsolationAdapter,
    factory,
)

import hephaestus.agents.codex_isolation as iso


def _digest(value):
    return iso.canonical_sha256(value)


def _git_receipt(tmp_path):
    worktree = str((tmp_path / "worktree").resolve())
    git_dir = str((tmp_path / "git-dir").resolve())
    common_dir = str((tmp_path / "common-dir").resolve())
    index = str((tmp_path / "index").resolve())
    repository_config = str((tmp_path / "config").resolve())
    worktree_config = str((tmp_path / "config.worktree").resolve())
    fixed = (
        ("GIT_ATTR_NOSYSTEM", "1"),
        ("GIT_CONFIG_GLOBAL", "/dev/null"),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_DIR", git_dir),
        ("GIT_INDEX_FILE", index),
        ("GIT_NO_REPLACE_OBJECTS", "1"),
        ("GIT_OPTIONAL_LOCKS", "0"),
        ("GIT_WORK_TREE", worktree),
    )
    return iso.CodexGitReceiptV1(
        schema_version=1,
        canonical_worktree=worktree,
        git_dir=git_dir,
        common_dir=common_dir,
        index=index,
        repository_config=repository_config,
        worktree_config=worktree_config,
        fixed_environment=fixed,
        protected_paths=(str((tmp_path / "worktree" / ".git").resolve()),),
        read_only_paths=(git_dir, common_dir, index, repository_config, worktree_config),
        read_write_paths=(worktree,),
        identities=(("git_dir", (1, 2, 0o40700, 1000, 0, 10)),),
        digests=(("index", "2" * 64),),
    )


def _policy(tmp_path):
    worktree = str((tmp_path / "worktree").resolve())
    receipt = _git_receipt(tmp_path)
    return iso.CodexExecutionPolicyV1(
        schema_version=1,
        read_only_mounts=(
            str((tmp_path / "readonly").resolve()),
            *receipt.read_only_paths,
        ),
        read_write_mounts=(worktree,),
        protected_overlay_mounts=(str((tmp_path / "worktree" / ".git").resolve()),),
        provider_relay="vsock://2:443",
        command_network="deny",
        max_output_bytes=4096,
        term_grace_seconds=0.5,
        kill_grace_seconds=0.5,
        pipe_close_grace_seconds=0.5,
        inventory_quiescence_seconds=0.1,
        total_deadline=1000.0,
    )


def _request(tmp_path):
    policy = _policy(tmp_path)
    receipt = _git_receipt(tmp_path)
    command = ("codex-host", "exec", "--json", "bound prompt")
    environment = tuple(
        sorted(
            (
                ("CODEX_HOME", str((tmp_path / "profile").resolve())),
                *receipt.fixed_environment,
            )
        )
    )
    worktree = str((tmp_path / "worktree").resolve())
    identity = (
        "HomericIntelligence/Hephaestus",
        3019,
        "implementer",
        worktree,
        "gpt-6.2-sol",
        "session-3019",
    )
    session = "session-3019"
    return iso.CodexIsolationRequestV1(
        schema_version=1,
        run_nonce="a" * 64,
        entry_point_name="production-v1",
        adapter_api_version=1,
        package_version="1.0.0",
        deployment_lock_digest="b" * 64,
        wheel_digest="c" * 64,
        installed_tree_digest="d" * 64,
        command=command,
        command_digest=_digest(command),
        executable_platform="linux",
        executable_target="x86_64-unknown-linux-musl",
        executable_release="codex-cli 0.172.0",
        executable_asset_name="codex-x86_64-unknown-linux-musl",
        executable_path=str((tmp_path / "codex-x86_64-unknown-linux-musl").resolve()),
        executable_digest="e" * 64,
        executable_file_identity=(1, 2, 0o100500, 1000, 64, 10),
        guest_image_digest="f" * 64,
        environment=environment,
        environment_digest=_digest(environment),
        prompt="Bound issue prompt",
        prompt_digest=_digest("Bound issue prompt"),
        worktree_path=worktree,
        private_profile_path=str((tmp_path / "profile").resolve()),
        policy=policy,
        policy_digest=_digest(policy),
        git_receipt=receipt,
        git_receipt_digest=_digest(receipt),
        repository=identity[0],
        issue=identity[1],
        role=identity[2],
        worktree_identity=identity[3],
        model=identity[4],
        session=session,
        session_identity_digest=_digest(identity),
        monotonic_deadline=time.monotonic() + 300.0,
    )


def _fake_subprocess(
    *,
    start_rc=0,
    start_output=b"codex-cli 0.172.0\n",
    version_output=b"codex-cli 0.172.0\n",
    timeout=False,
):
    def run(args, **kwargs):
        argv = list(args)
        if argv[1] == "start":
            if timeout:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
            return subprocess.CompletedProcess(argv, start_rc, start_output, b"")
        if argv[1] == "create":
            return subprocess.CompletedProcess(argv, 0, b"container-id\n", b"")
        if argv[1] == "top":
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[1] == "kill":
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[1] == "wait":
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if (
            len(argv) >= 2
            and not argv[0].endswith("podman")
            and argv[0].endswith("codex-x86_64-unknown-linux-musl")
        ):
            return subprocess.CompletedProcess(argv, 0, version_output, b"")
        return subprocess.CompletedProcess(argv, 1, b"", b"")

    return SimpleNamespace(
        run=run,
        DEVNULL=subprocess.DEVNULL,
        PIPE=subprocess.PIPE,
        TimeoutExpired=subprocess.TimeoutExpired,
        CalledProcessError=subprocess.CalledProcessError,
        CompletedProcess=subprocess.CompletedProcess,
    )


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(lifecycle_module, "subprocess", _fake_subprocess())

    def _build():
        return PodmanIsolationAdapter()

    return _build


def _test_prepared(adapter_instance, request):
    return adapter_instance.prepare(request)


def test_factory_returns_adapter_with_required_surface() -> None:
    adapter = factory()
    assert callable(adapter.prepare)
    assert callable(adapter.invoke)
    assert callable(adapter.destroy)
    assert isinstance(adapter.adapter_distribution, str)
    assert isinstance(adapter.adapter_version, str)


def test_prepare_binds_the_request(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lifecycle_module, "subprocess", _fake_subprocess())
    request = _request(tmp_path)
    prepared = PodmanIsolationAdapter().prepare(request)
    assert isinstance(prepared, iso.CodexIsolationPreparedV1)
    assert prepared.request_nonce == request.run_nonce
    assert prepared.request_digest == iso.canonical_sha256(request)
    assert prepared.guest_image_digest == request.guest_image_digest
    assert prepared.adapter_package_digest == request.installed_tree_digest
    assert prepared.executable_digest == request.executable_digest
    assert prepared.elf_platform == "linux"
    assert prepared.elf_target == request.executable_target
    assert prepared.guest_file_identity == request.executable_file_identity
    assert iso.parse_version_output(prepared.version_output) is not None
    assert prepared.preparation_deadline <= request.monotonic_deadline


def test_invoke_returns_evidence_bound_to_request(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lifecycle_module, "subprocess", _fake_subprocess())
    request = _request(tmp_path)
    adapter = PodmanIsolationAdapter()
    prepared = adapter.prepare(request)
    result = adapter.invoke(prepared, str(tmp_path / "profile" / "auth.json"))
    assert isinstance(result, iso.CodexIsolationResultV1)
    assert result.adapter_identity == request.entry_point_name
    assert result.adapter_version == request.package_version
    assert result.request_nonce == request.run_nonce
    assert result.request_digest == iso.canonical_sha256(request)
    assert result.guest_boot_nonce == prepared.guest_boot_nonce
    assert result.prepared_record_digest == iso.canonical_sha256(prepared)
    assert result.policy_digest == request.policy_digest
    assert result.executable_digest == request.executable_digest
    assert result.git_receipt_digest == request.git_receipt_digest
    assert result.session_identity_digest == request.session_identity_digest
    assert result.pipes_closed is True
    assert len(result.inventories) >= 2
    assert all(item.complete for item in result.inventories)
    assert result.exit_status == 0
    assert result.error_code is None
    assert "Bound issue prompt" not in result.output


def test_invoke_reports_timeout(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lifecycle_module, "subprocess", _fake_subprocess(timeout=True))
    request = _request(tmp_path)
    adapter = PodmanIsolationAdapter()
    prepared = adapter.prepare(request)
    result = adapter.invoke(prepared, str(tmp_path / "profile" / "auth.json"))
    assert result.error_code == "codex_adapter_timeout"
    assert result.pipes_closed is True


def test_destroy_returns_none(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lifecycle_module, "subprocess", _fake_subprocess())
    request = _request(tmp_path)
    adapter = PodmanIsolationAdapter()
    prepared = adapter.prepare(request)
    assert adapter.destroy(prepared) is None


def test_prepare_rejects_a_missing_executable(tmp_path, monkeypatch) -> None:
    def run(args, **kwargs):
        raise subprocess.CalledProcessError(127, args)

    monkeypatch.setattr(
        lifecycle_module,
        "subprocess",
        SimpleNamespace(
            run=run,
            DEVNULL=subprocess.DEVNULL,
            PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired,
            CalledProcessError=subprocess.CalledProcessError,
            CompletedProcess=subprocess.CompletedProcess,
        ),
    )
    request = _request(tmp_path)
    with pytest.raises(AdapterError):
        PodmanIsolationAdapter().prepare(request)
