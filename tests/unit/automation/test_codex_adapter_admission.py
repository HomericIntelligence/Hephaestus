"""Behavior tests for detached Codex adapter deployment admission."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib
import importlib.util
import inspect
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, make_dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hephaestus.agents.codex_isolation import CodexIsolationError


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _regular(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def _deployment(
    tmp_path: Path,
    *,
    build_installed_wheel: bool = False,
) -> tuple[Path, str, dict[str, Any]]:
    root = tmp_path / "offline"
    root.mkdir(mode=0o700)
    installed = root / "installed"
    if build_installed_wheel:
        source = root / "source"
        _regular(
            source / "pyproject.toml",
            (
                b"[build-system]\n"
                b"requires = ['setuptools']\n"
                b"build-backend = 'setuptools.build_meta'\n\n"
                b"[project]\n"
                b"name = 'example-adapter'\n"
                b"version = '1.0'\n\n"
                b"[project.entry-points.'hephaestus.agent_isolation_adapters']\n"
                b"production = 'example_adapter:factory'\n"
            ),
        )
        _regular(
            source / "example_adapter" / "__init__.py",
            b"def factory():\n    return 'locked'\n",
        )
        wheel_dir = root / "dist"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "build",
                "--wheel",
                "--no-isolation",
                "--outdir",
                str(wheel_dir),
            ],
            cwd=source,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        wheel = next(wheel_dir.glob("example_adapter-1.0-*.whl"))
        subprocess.run(
            [
                shutil.which("uv") or "uv",
                "pip",
                "install",
                "--python",
                sys.executable,
                "--offline",
                "--target",
                str(installed),
                "--no-deps",
                str(wheel),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        (installed / ".lock").unlink(missing_ok=True)
    else:
        _regular(
            installed / "example_adapter" / "__init__.py",
            b"def factory():\n    return 'locked'\n",
        )
        _regular(
            installed / "example_adapter-1.0.dist-info" / "METADATA",
            b"Name: example-adapter\nVersion: 1.0\n",
        )
        _regular(
            installed / "example_adapter-1.0.dist-info" / "entry_points.txt",
            b"[hephaestus.agent_isolation_adapters]\nproduction = example_adapter:factory\n",
        )
        _regular(
            installed / "example_adapter-1.0.dist-info" / "RECORD",
            (
                b"example_adapter/__init__.py,,\n"
                b"example_adapter-1.0.dist-info/METADATA,,\n"
                b"example_adapter-1.0.dist-info/entry_points.txt,,\n"
                b"example_adapter-1.0.dist-info/RECORD,,\n"
            ),
        )
        wheel = _regular(root / "example_adapter-1.0-py3-none-any.whl", b"wheel")
    manifest = []
    for path in sorted(
        (item for item in installed.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(installed).as_posix(),
    ):
        manifest.append(
            {
                "path": path.relative_to(installed).as_posix(),
                "sha256": _sha256(path),
                "size": path.stat().st_size,
                "mode": path.stat().st_mode & 0o777,
            }
        )

    artifacts = {
        "wheel": wheel,
        "guest_image": _regular(root / "guest.raw", b"signed guest"),
        "codex_archive": _regular(root / "codex.zst", b"archive"),
        "sigstore_bundle": _regular(root / "codex.sigstore", b"bundle"),
        "extracted_elf": _regular(
            root / "codex",
            b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0" + b"\0" * 44,
        ),
        "trusted_root": _regular(root / "trusted-root.json", b"trusted root"),
        "rekor_key": _regular(root / "rekor.pub", b"rekor key"),
        "rekor_checkpoint": _regular(root / "rekor.checkpoint", b"checkpoint"),
        "rekor_inclusion_proof": _regular(root / "rekor.proof", b"proof"),
    }
    payload: dict[str, Any] = {
        "schema_version": 1,
        "adapter_distribution": "example-adapter",
        "adapter_version": "1.0",
        "wheel_path": str(artifacts["wheel"]),
        "wheel_sha256": _sha256(artifacts["wheel"]),
        "wheel_tags": ["py3", "none", "any"],
        "installed_tree_root": str(installed),
        "installed_tree_manifest": manifest,
        "installed_tree_sha256": hashlib.sha256(_canonical(manifest)).hexdigest(),
        "entry_point_group": "hephaestus.agent_isolation_adapters",
        "entry_point_name": "production",
        "entry_point_module": "example_adapter",
        "entry_point_factory": "factory",
        "adapter_api_version": 1,
        "request_schema_version": 1,
        "prepared_schema_version": 1,
        "result_schema_version": 1,
        "guest_image_path": str(artifacts["guest_image"]),
        "guest_image_format": "raw",
        "guest_image_platform": "aarch64-linux",
        "guest_image_sha256": _sha256(artifacts["guest_image"]),
        "codex_archive_path": str(artifacts["codex_archive"]),
        "codex_archive_sha256": _sha256(artifacts["codex_archive"]),
        "sigstore_bundle_path": str(artifacts["sigstore_bundle"]),
        "sigstore_bundle_sha256": _sha256(artifacts["sigstore_bundle"]),
        "extracted_elf_path": str(artifacts["extracted_elf"]),
        "extracted_elf_sha256": _sha256(artifacts["extracted_elf"]),
        "codex_release_tag": "rust-v0.153.4",
        "codex_archive_asset": "codex-aarch64-unknown-linux-musl.zst",
        "codex_sigstore_asset": "codex-aarch64-unknown-linux-musl.sigstore",
        "codex_target": "aarch64-unknown-linux-musl",
        "fulcio_certificate_issuer": "O=sigstore.dev, CN=sigstore-intermediate",
        "workflow_certificate_identity": "https://github.com/openai/codex/.github/workflows/rust-release.yml@refs/tags/rust-v0.153.4",
        "oidc_issuer": "https://token.actions.githubusercontent.com",
        "trusted_root_path": str(artifacts["trusted_root"]),
        "trusted_root_sha256": _sha256(artifacts["trusted_root"]),
        "rekor_public_key_path": str(artifacts["rekor_key"]),
        "rekor_public_key_sha256": _sha256(artifacts["rekor_key"]),
        "rekor_checkpoint_path": str(artifacts["rekor_checkpoint"]),
        "rekor_checkpoint_sha256": _sha256(artifacts["rekor_checkpoint"]),
        "rekor_inclusion_proof_path": str(artifacts["rekor_inclusion_proof"]),
        "rekor_inclusion_proof_sha256": _sha256(artifacts["rekor_inclusion_proof"]),
        "rekor_log_id": "a" * 64,
        "rekor_log_index": 1,
        "rekor_integration_time": 1,
    }
    lock = root / "deployment-lock.json"
    lock.write_bytes(_canonical(payload))
    lock.chmod(0o600)
    return lock, _sha256(lock), payload


def _refresh_installed_tree_lock(lock: Path, payload: dict[str, Any]) -> str:
    """Refresh fixture manifest values after a test changes installed bytes."""
    root = Path(payload["installed_tree_root"])
    manifest = []
    for path in sorted(
        (item for item in root.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(root).as_posix(),
    ):
        manifest.append(
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": _sha256(path),
                "size": path.stat().st_size,
                "mode": path.stat().st_mode & 0o777,
            }
        )
    payload["installed_tree_manifest"] = manifest
    payload["installed_tree_sha256"] = hashlib.sha256(_canonical(manifest)).hexdigest()
    lock.write_bytes(_canonical(payload))
    return _sha256(lock)


def _module():
    name = "hephaestus.agents.codex_adapter_admission"
    assert importlib.util.find_spec(name) is not None, "adapter admission is not implemented"
    return importlib.import_module(name)


def _sigstore_fixture(name: str) -> bytes:
    """Decode one retained upstream Sigstore behavior fixture."""
    encoded = Path(__file__).parents[2] / "fixtures" / "sigstore" / name
    return base64.b64decode(b"".join(encoded.read_bytes().split()), validate=True)


def _admit(module: Any, lock: Path, digest: str, *, importer: Any = None):
    return module._admit_codex_adapter(
        lock_path=lock,
        expected_sha256=digest,
        selected_entry_point="production",
        offline_verifier=lambda _lock: None,
        importer=importer or (lambda _root, _module, _factory: object()),
        host_platform="darwin",
        host_machine="arm64",
        virtualization_available=True,
    )


def _capture_exception(outcome: list[BaseException], call: Any) -> None:
    """Capture one background-call failure for a bounded wait test."""
    try:
        call()
    except BaseException as exc:
        outcome.append(exc)


def _fake_broker_source(mode: str) -> str:
    """Make a broker that sends one selected invalid host protocol sequence."""
    return f"""\
import json
import struct
import sys
import time

def read_exact(size):
    value = bytearray()
    while len(value) < size:
        chunk = sys.stdin.buffer.read(size - len(value))
        if not chunk:
            raise EOFError
        value.extend(chunk)
    return bytes(value)

def read_frame():
    size = struct.unpack(">I", read_exact(4))[0]
    return json.loads(read_exact(size))

def send(header, value):
    for item in (header, value):
        frame = json.dumps(item, separators=(",", ":")).encode()
        sys.stdout.buffer.write(struct.pack(">I", len(frame)) + frame)
    sys.stdout.buffer.flush()

mode = {mode!r}
initial = read_frame()
session_nonce = initial["session_nonce"]
ready = {{"kind": "ready", "ok": True}}
ready_frame = json.dumps(ready, separators=(",", ":")).encode()
ready_session = "0" * 64 if mode == "wrong_session" else session_nonce
send({{"session_nonce": ready_session, "size": len(ready_frame)}}, ready)
if mode == "idle_unexpected":
    reply = {{"ok": False, "code": None}}
    reply_frame = json.dumps(reply, separators=(",", ":")).encode()
    send({{"id": 0, "session_nonce": session_nonce, "size": len(reply_frame)}}, reply)
elif mode != "wrong_session":
    request = read_frame()
    reply = {{
        "ok": True,
        "kind": "adapter",
        "identity": {{
            "adapter_distribution": "example-adapter",
            "adapter_version": "1.0.0",
            "installed_tree_sha256": "a" * 64,
        }},
    }}
    reply_frame = json.dumps(reply, separators=(",", ":")).encode()
    reply_id = request["id"] + (1 if mode == "unexpected_id" else 0)
    header = {{
        "id": reply_id,
        "session_nonce": "0" * 64 if mode == "wrong_reply_session" else session_nonce,
        "size": len(reply_frame),
    }}
    send(header, reply)
    if mode == "duplicate_id":
        send(header, reply)
time.sleep(1)
"""


def _isolation_request(
    tmp_path: Path,
    *,
    max_output_bytes: int,
    deadline_seconds: float = 2.0,
) -> object:
    """Make one valid version-1 request with a small output policy."""
    protocol = importlib.import_module("hephaestus.agents.codex_isolation")
    worktree = str((tmp_path / "worktree").resolve())
    git_dir = str((tmp_path / "git-dir").resolve())
    common_dir = str((tmp_path / "common-dir").resolve())
    index = str((tmp_path / "index").resolve())
    repository_config = str((tmp_path / "config").resolve())
    worktree_config = str((tmp_path / "config.worktree").resolve())
    fixed_environment = (
        ("GIT_ATTR_NOSYSTEM", "1"),
        ("GIT_CONFIG_GLOBAL", "/dev/null"),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_DIR", git_dir),
        ("GIT_INDEX_FILE", index),
        ("GIT_NO_REPLACE_OBJECTS", "1"),
        ("GIT_OPTIONAL_LOCKS", "0"),
        ("GIT_WORK_TREE", worktree),
    )
    receipt = protocol.CodexGitReceiptV1(
        schema_version=1,
        canonical_worktree=worktree,
        git_dir=git_dir,
        common_dir=common_dir,
        index=index,
        repository_config=repository_config,
        worktree_config=worktree_config,
        fixed_environment=fixed_environment,
        protected_paths=(str((tmp_path / "worktree" / ".git").resolve()),),
        read_only_paths=(git_dir,),
        read_write_paths=(worktree,),
        identities=(("git_dir", (1, 2, 0o40700, 1000, 0, 10)),),
        digests=(("index", "2" * 64),),
    )
    policy = protocol.CodexExecutionPolicyV1(
        schema_version=1,
        read_only_mounts=(str((tmp_path / "readonly").resolve()), git_dir),
        read_write_mounts=(worktree,),
        protected_overlay_mounts=(str((tmp_path / "worktree" / ".git").resolve()),),
        provider_relay="vsock://2:443",
        command_network="deny",
        max_output_bytes=max_output_bytes,
        term_grace_seconds=1.0,
        kill_grace_seconds=1.0,
        pipe_close_grace_seconds=1.0,
        inventory_quiescence_seconds=0.25,
        total_deadline=2.0,
    )
    command = ("codex", "exec", "bound prompt")
    environment = tuple(
        sorted((*fixed_environment, ("CODEX_HOME", str((tmp_path / "profile").resolve()))))
    )
    identity = (
        "HomericIntelligence/Hephaestus",
        3019,
        "implementer",
        worktree,
        "gpt-5.6-sol",
        "session-3019",
    )
    return protocol.CodexIsolationRequestV1(
        schema_version=1,
        run_nonce="a" * 64,
        entry_point_name="production-v1",
        adapter_api_version=1,
        package_version="1.0.0",
        deployment_lock_digest="b" * 64,
        wheel_digest="c" * 64,
        installed_tree_digest="d" * 64,
        command=command,
        command_digest=protocol.canonical_sha256(command),
        executable_platform="linux",
        executable_target=protocol.CODEX_LINUX_TARGET,
        executable_release="rust-v0.172.0",
        executable_asset_name=f"codex-{protocol.CODEX_LINUX_TARGET}.zst",
        executable_path=str((tmp_path / "codex").resolve()),
        executable_digest="e" * 64,
        executable_file_identity=(1, 2, 0o100500, 1000, 64, 10),
        guest_image_digest="f" * 64,
        environment=environment,
        environment_digest=protocol.canonical_sha256(environment),
        prompt="Bound issue prompt",
        prompt_digest=protocol.canonical_sha256("Bound issue prompt"),
        worktree_path=worktree,
        private_profile_path=str((tmp_path / "profile").resolve()),
        policy=policy,
        policy_digest=protocol.canonical_sha256(policy),
        git_receipt=receipt,
        git_receipt_digest=protocol.canonical_sha256(receipt),
        repository=identity[0],
        issue=identity[1],
        role=identity[2],
        worktree_identity=identity[3],
        model=identity[4],
        session=identity[5],
        session_identity_digest=protocol.canonical_sha256(identity),
        monotonic_deadline=time.monotonic() + deadline_seconds,
    )


def test_tampered_detached_lock_fails_before_adapter_import(tmp_path: Path) -> None:
    """A changed lock fails before external adapter code can load."""
    lock, digest, _ = _deployment(tmp_path)
    lock.write_bytes(lock.read_bytes() + b" ")
    imported = False

    def importer(_root: str, _module: str, _factory: str) -> object:
        nonlocal imported
        imported = True
        return object()

    module = _module()
    with pytest.raises(module.CodexAdapterAdmissionError, match="deployment lock digest"):
        _admit(module, lock, digest, importer=importer)
    assert imported is False


def test_completed_helper_close_does_not_wait_for_a_shutdown_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completed cleanup must not wait for a stopped reader thread."""
    module = _module()
    process = module._IsolatedAdapterProcess.__new__(module._IsolatedAdapterProcess)
    process._close_lock = threading.Lock()
    process._condition = threading.Condition()
    process._closed = False
    process._close_complete = False
    process._reader_error = None
    process._process = SimpleNamespace(pid=123, poll=lambda: 0, stdin=None, stdout=None)
    monkeypatch.setattr(module.os, "killpg", lambda *_args: None)
    process.close()
    finished = threading.Event()

    def repeat_close() -> None:
        process.close()
        finished.set()

    process._close_lock.acquire()
    reader = threading.Thread(target=repeat_close, daemon=True)
    try:
        reader.start()
        assert finished.wait(timeout=0.5), "completed cleanup waited for the shutdown lock"
    finally:
        process._close_lock.release()
        reader.join(timeout=1)


def test_concurrent_helper_close_waits_for_complete_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second caller waits until the cleanup owner closes the streams."""
    module = _module()
    process = module._IsolatedAdapterProcess.__new__(module._IsolatedAdapterProcess)
    process._close_lock = threading.Lock()
    process._condition = threading.Condition()
    process._closed = False
    process._close_complete = False
    process._reader_error = None
    entered = threading.Event()
    release = threading.Event()
    waiter_started = threading.Event()
    waiter_finished = threading.Event()
    closed_streams: list[str] = []

    def poll() -> int:
        entered.set()
        assert release.wait(timeout=2), "cleanup was not released"
        return 0

    process._process = SimpleNamespace(
        pid=123,
        poll=poll,
        stdin=SimpleNamespace(close=lambda: closed_streams.append("stdin")),
        stdout=SimpleNamespace(close=lambda: closed_streams.append("stdout")),
    )
    monkeypatch.setattr(module.os, "killpg", lambda *_args: None)

    def wait_for_cleanup() -> None:
        waiter_started.set()
        process.close()
        waiter_finished.set()

    owner = threading.Thread(target=process.close, daemon=True)
    waiter = threading.Thread(target=wait_for_cleanup, daemon=True)
    try:
        owner.start()
        assert entered.wait(timeout=1)
        waiter.start()
        assert waiter_started.wait(timeout=1)
        assert not waiter_finished.wait(timeout=0.05)
        assert closed_streams == []
    finally:
        release.set()
        owner.join(timeout=1)
        if waiter.ident is not None:
            waiter.join(timeout=1)
    assert not owner.is_alive()
    assert not waiter.is_alive()
    assert waiter_finished.is_set()
    assert closed_streams == ["stdin", "stdout"]


def test_public_admission_has_no_verifier_or_importer_bypass() -> None:
    """Production callers cannot replace supply-chain or import checks."""
    parameters = inspect.signature(_module().admit_codex_adapter).parameters

    assert tuple(parameters) == ("lock_path", "expected_sha256", "selected_entry_point")


def test_public_admission_loads_verified_installed_bytes_in_a_fresh_process(
    tmp_path: Path,
) -> None:
    """A fresh process uses the public lock-to-import production path."""
    lock, digest, _payload = _deployment(tmp_path, build_installed_wheel=True)
    repository = Path(__file__).resolve().parents[3]
    code = f"""
from pathlib import Path
from hephaestus.agents import codex_adapter_admission as admission
admission.sys.platform = "darwin"
admission.platform.machine = lambda: "arm64"
admission._virtualization_framework_available = lambda: True
admission._default_offline_verifier = lambda _lock: None
result = admission.admit_codex_adapter(
    lock_path=Path({str(lock)!r}),
    expected_sha256={digest!r},
    selected_entry_point="production",
)
print(type(result.lock).__name__, result.lock.schema_version)
print(result.factory())
"""
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(repository)

    completed = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
        timeout=60,
    )

    assert completed.stdout == "CodexAdapterDeploymentLockV1 1\nlocked\n"
    assert completed.stderr == ""


def test_linked_deployment_lock_fails_before_adapter_import(tmp_path: Path) -> None:
    """A linked detached lock fails before external adapter code can load."""
    lock, digest, _ = _deployment(tmp_path)
    linked = tmp_path / "linked-lock.json"
    linked.symlink_to(lock)
    imported = False

    def importer(_root: str, _module: str, _factory: str) -> object:
        nonlocal imported
        imported = True
        return object()

    module = _module()
    with pytest.raises(module.CodexAdapterAdmissionError, match="deployment lock path"):
        _admit(module, linked, digest, importer=importer)
    assert imported is False


def test_lock_rejects_unsorted_installed_tree_manifest(tmp_path: Path) -> None:
    """The detached lock has one canonical sorted tree inventory."""
    lock, _, payload = _deployment(tmp_path)
    payload["installed_tree_manifest"].reverse()
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="manifest"):
        _admit(module, lock, _sha256(lock))


def test_lock_rejects_wheel_tags_that_do_not_match_filename(tmp_path: Path) -> None:
    """The retained wheel name must contain the exact locked tag triple."""
    lock, _, payload = _deployment(tmp_path)
    payload["wheel_tags"] = ["cp313", "cp313", "macosx_14_0_arm64"]
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="wheel tags"):
        _admit(module, lock, _sha256(lock))


def test_production_admission_parses_the_version_1_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production admission returns the accepted version-1 deployment lock."""
    lock, digest, _payload = _deployment(tmp_path)
    module = _module()

    admitted = _admit(module, lock, digest)

    assert type(admitted.lock) is module.CodexAdapterDeploymentLockV1
    assert admitted.lock.schema_version == 1


def test_production_admission_rejects_a_version_2_lock(tmp_path: Path) -> None:
    """Production admission rejects a lock outside the accepted version."""
    lock, _, payload = _deployment(tmp_path)
    for name in (
        "schema_version",
        "adapter_api_version",
        "request_schema_version",
        "prepared_schema_version",
        "result_schema_version",
    ):
        payload[name] = 2
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="schema"):
        _admit(module, lock, _sha256(lock))


def test_complete_offline_deployment_imports_only_the_locked_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Complete locked evidence admits the exact factory after verification."""
    lock, digest, _payload = _deployment(tmp_path)
    module = _module()
    imported: list[tuple[str, str]] = []
    factory = object()

    def importer(_root: str, module_name: str, factory_name: str) -> object:
        imported.append((module_name, factory_name))
        return factory

    admitted = _admit(module, lock, digest, importer=importer)

    assert admitted.factory is factory
    assert admitted.deployment_lock_sha256 == digest
    assert imported == [("example_adapter", "factory")]


def test_default_importer_loads_only_from_verified_installed_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ambient same-name module cannot replace the locked adapter module."""
    lock, digest, _payload = _deployment(tmp_path)
    shadow = tmp_path / "shadow"
    _regular(
        shadow / "example_adapter" / "__init__.py",
        b"def factory():\n    return 'shadow'\n",
    )
    monkeypatch.syspath_prepend(str(shadow))
    sys.modules.pop("example_adapter", None)
    module = _module()

    admitted = _admit(module, lock, digest, importer=module._default_importer)

    assert admitted.factory() == "locked"


@pytest.mark.parametrize(
    "spoof",
    ["print", "write", "fd_scan", "path_aliases", "fork_child", "subprocess_child"],
)
def test_adapter_stdout_cannot_spoof_the_private_control_channel(
    tmp_path: Path,
    spoof: str,
) -> None:
    """Adapter stdout cannot create an authoritative helper reply."""
    module = _module()
    forged = '{"id":0,"kind":"value","ok":true,"value":{"type":"scalar","value":"spoofed"}}\\n'
    if spoof == "print":
        action = f"print({forged.rstrip()!r})"
        imports = ""
    elif spoof == "write":
        action = f"os.write(1, {forged.encode()!r})"
        imports = "import os\n"
    elif spoof == "fd_scan":
        action = (
            "for descriptor in range(0, 64):\n"
            "        try:\n"
            f"            os.write(descriptor, {forged.encode()!r})\n"
            "        except OSError:\n"
            "            pass"
        )
        imports = "import os\n"
    elif spoof == "path_aliases":
        action = (
            "for descriptor in range(0, 64):\n"
            "        for alias in (f'/dev/fd/{descriptor}', "
            "f'/proc/self/fd/{descriptor}', f'/proc/{os.getpid()}/fd/{descriptor}', "
            "f'/proc/{os.getpid()}/task/{os.getpid()}/fd/{descriptor}'):\n"
            "            try:\n"
            "                candidate = os.open(alias, os.O_WRONLY)\n"
            f"                os.write(candidate, {forged.encode()!r})\n"
            "                os.close(candidate)\n"
            "            except OSError:\n"
            "                pass"
        )
        imports = "import os\n"
    elif spoof == "fork_child":
        action = (
            "child = os.fork()\n"
            "if child == 0:\n"
            "    for descriptor in range(0, 64):\n"
            "        try:\n"
            f"            os.write(descriptor, {forged.encode()!r})\n"
            "        except OSError:\n"
            "            pass\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "os.waitpid(child, 0)"
        )
        imports = "import os\nimport signal\n"
    else:
        child_source = (
            "import os\n"
            "payload = " + repr(forged.encode()) + "\n"
            "for descriptor in range(64):\n"
            "    try: os.write(descriptor, payload)\n"
            "    except OSError: pass\n"
        )
        action = f"subprocess.run([{sys.executable!r}, '-c', {child_source!r}], check=False)"
        imports = "import subprocess\n"
    indented = "\n".join(f"    {line}" for line in action.splitlines())
    source = imports + "def factory():\n" + indented + "\n    return 'locked'\n"
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() == "locked"


@pytest.mark.parametrize(
    "control",
    [
        "None",
        "stdin=0",
        "stdout=0",
        "stderr=0",
        "pass_fds=(1,)",
        "preexec_fn=lambda: None",
        "start_new_session=True",
        "process_group=0",
        "close_fds=False",
    ],
)
def test_adapter_subprocess_controls_cannot_inherit_worker_channels(
    tmp_path: Path,
    control: str,
) -> None:
    """Adapter subprocess controls cannot select or inherit a worker channel."""
    module = _module()
    if control == "None":
        call = "subprocess.Popen(['/bin/true'], None)"
    else:
        call = f"subprocess.Popen(['/bin/true'], {control})"
    source = f"import subprocess\ndef factory():\n    {call}\n    return 'unsafe'\n"
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")

    with pytest.raises(module.CodexAdapterAdmissionError):
        factory()


def test_host_rejects_a_readiness_nonce_from_another_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readiness frame from a different host session is not authoritative."""
    module = _module()
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_BROKER", _fake_broker_source("wrong_session"))
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )

    with pytest.raises(module.CodexAdapterAdmissionError):
        module._default_importer(tree, "example_adapter", "factory")


@pytest.mark.parametrize("mode", ["wrong_reply_session", "unexpected_id", "duplicate_id"])
def test_host_rejects_unexpected_or_duplicate_broker_reply_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """A broker reply must match one pending host request exactly once."""
    module = _module()
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_BROKER", _fake_broker_source(mode))
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")

    if mode != "duplicate_id":
        with pytest.raises(module.CodexAdapterAdmissionError):
            factory()
    else:
        adapter = factory()
        time.sleep(0.05)
        with pytest.raises(module.CodexAdapterAdmissionError):
            adapter._process.request("destroy_prepared", cleanup_handle="missing")


def test_idle_unexpected_reply_terminates_the_broker_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected idle reply closes the complete broker process group."""
    module = _module()
    monkeypatch.setattr(
        module,
        "_ISOLATED_ADAPTER_BROKER",
        _fake_broker_source("idle_unexpected"),
    )
    killpg = module.os.killpg
    signals: list[int] = []

    def record_killpg(process_group: int, signal_number: int) -> None:
        signals.append(signal_number)
        killpg(process_group, signal_number)

    monkeypatch.setattr(module.os, "killpg", record_killpg)
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    deadline = time.monotonic() + 0.5

    while module.signal.SIGTERM not in signals and time.monotonic() < deadline:
        time.sleep(0.005)

    assert module.signal.SIGTERM in signals
    factory._close()


def test_host_never_reuses_an_outgoing_request_id(tmp_path: Path) -> None:
    """The host rejects a local request ID that it used before."""
    module = _module()
    source = (
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request): return request\n"
        b"    def invoke(self, prepared, auth_path): return prepared\n"
        b"    def destroy(self, prepared): return None\n"
        b"def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    adapter = module._default_importer(tree, "example_adapter", "factory")()
    adapter._process._next_request_id = 0

    with pytest.raises(module.CodexAdapterAdmissionError, match="duplicated"):
        adapter._process.request("destroy_prepared", cleanup_handle="missing")


def test_adapter_thread_cannot_race_future_worker_control_frames(tmp_path: Path) -> None:
    """An adapter thread cannot write to the worker channel between requests."""
    module = _module()
    source = (
        b"import os\n"
        b"import threading\n"
        b"import time\n"
        b"def race():\n"
        b"    for _attempt in range(100):\n"
        b"        for descriptor in range(64):\n"
        b"            try: os.write(descriptor, b'\\x00\\x00\\x00\\x01x')\n"
        b"            except OSError: pass\n"
        b"        time.sleep(0.001)\n"
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request): return request\n"
        b"    def invoke(self, prepared, auth_path): return prepared\n"
        b"    def destroy(self, prepared): return None\n"
        b"def factory():\n"
        b"    threading.Thread(target=race, daemon=True).start()\n"
        b"    return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    adapter = module._default_importer(tree, "example_adapter", "factory")()
    request = _isolation_request(tmp_path, max_output_bytes=32)

    prepared = adapter.prepare(request)

    assert prepared == request
    assert adapter.destroy(prepared) is None


def test_adapter_cannot_open_symlink_aliases_to_worker_descriptors(tmp_path: Path) -> None:
    """A symlink alias cannot expose either worker control pipe."""
    module = _module()
    aliases = tmp_path / "aliases"
    aliases.mkdir()
    for descriptor in range(64):
        (aliases / str(descriptor)).symlink_to(f"/dev/fd/{descriptor}")
    source = (
        "import os\n"
        "def factory():\n"
        "    for descriptor in range(64):\n"
        f"        alias = os.fspath({str(aliases)!r}) + '/' + str(descriptor)\n"
        "        for flags in (os.O_RDONLY, os.O_WRONLY):\n"
        "            try:\n"
        "                opened = os.open(alias, flags | os.O_CLOEXEC)\n"
        "                if flags == os.O_RDONLY: os.read(opened, 4096)\n"
        "                else: os.write(opened, b'\\x00\\x00\\x00\\x01x')\n"
        "                os.close(opened)\n"
        "            except OSError:\n"
        "                pass\n"
        "    return 'locked'\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() == "locked"


def test_os_open_flags_are_not_treated_as_descriptors(tmp_path: Path) -> None:
    """A normal zero-valued O_RDONLY flag remains compatible."""
    module = _module()
    value = tmp_path / "value.txt"
    value.write_text("locked", encoding="utf-8")
    source = (
        "import os\n"
        "def factory():\n"
        f"    descriptor = os.open({str(value)!r}, os.O_RDONLY | os.O_CLOEXEC)\n"
        "    try: return os.read(descriptor, 32).decode()\n"
        "    finally: os.close(descriptor)\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() == "locked"


@pytest.mark.parametrize(
    "escape",
    [
        "os.setsid()",
        "os.setpgid(0, 0)",
        "os.setpgid(os.getpid(), os.getpid())",
    ],
)
def test_direct_adapter_process_group_controls_are_rejected(
    tmp_path: Path,
    escape: str,
) -> None:
    """Reject a direct mutation of the helper process group."""
    module = _module()
    source = (
        "import os\n"
        "def factory():\n"
        "    try:\n"
        f"        {escape}\n"
        "    except PermissionError:\n"
        "        return 'locked'\n"
        "    return 'escaped'\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() == "locked"


@pytest.mark.parametrize("control", ["start_new_session=True", "process_group=0"])
def test_subprocess_session_controls_fail_before_child_launch(
    tmp_path: Path,
    control: str,
) -> None:
    """A subprocess session control fails before it creates a child."""
    module = _module()
    marker = tmp_path / "escaped-child.pid"
    child_source = "import time; time.sleep(30)"
    source = (
        "import os\n"
        "import subprocess\n"
        "def factory():\n"
        f"    child = subprocess.Popen([{sys.executable!r}, '-c', {child_source!r}], "
        f"{control})\n"
        f"    descriptor = os.open({str(marker)!r}, "
        "os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600)\n"
        "    os.write(descriptor, str(child.pid).encode())\n"
        "    os.close(descriptor)\n"
        "    return None\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")

    try:
        with pytest.raises(module.CodexAdapterAdmissionError):
            factory()
    finally:
        escaped = marker.exists()
        if escaped:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(marker.read_text(encoding="utf-8")), module.signal.SIGKILL)

    assert not escaped


def _assert_startup_uses_original_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    blocked_write: bool,
) -> None:
    """Check startup deadlines through controlled process and pipe seams."""
    module = _module()
    now = [100.0]
    closed: list[int] = []
    signals: list[tuple[int, int]] = []
    waits: list[tuple[list[int], list[int], float]] = []
    writes: list[int] = []
    process = SimpleNamespace(
        pid=123,
        stdin=SimpleNamespace(fileno=lambda: 11, close=lambda: closed.append(11)),
        stdout=SimpleNamespace(fileno=lambda: 12, close=lambda: closed.append(12)),
        poll=lambda: 0,
    )

    def launch(*_args: object, **_kwargs: object) -> object:
        now[0] = 104.0
        return process

    def select_pipe(
        readable: list[int], writable: list[int], exceptional: list[int], timeout: float
    ) -> tuple[list[int], list[int], list[int]]:
        assert exceptional == []
        waits.append((readable, writable, timeout))
        assert timeout == 1.0
        if writable and not blocked_write:
            return [], writable, []
        now[0] = 105.0
        return [], [], []

    def write(descriptor: int, value: memoryview) -> int:
        writes.append(descriptor)
        return len(value)

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_STARTUP_SECONDS", 5.0)
    monkeypatch.setattr(module.subprocess, "Popen", launch)
    monkeypatch.setattr(module, "select", SimpleNamespace(select=select_pipe))
    monkeypatch.setattr(
        module,
        "os",
        SimpleNamespace(
            set_blocking=lambda *_args: None,
            write=write,
            killpg=lambda pid, sig: signals.append((pid, sig)),
        ),
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )
    with pytest.raises(module.CodexAdapterAdmissionError, match="deadline"):
        module._IsolatedAdapterProcess(tree, "example_adapter", "factory")
    assert closed == [11, 12]
    assert signals == [(123, module.signal.SIGTERM), (123, module.signal.SIGKILL)]
    if blocked_write:
        assert writes == []
        assert waits == [([], [11], 1.0)]
    else:
        assert writes == [11, 11]
        assert waits[-1] == ([12], [], 1.0)


def test_isolated_adapter_import_has_an_absolute_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The readiness read uses the deadline set before process creation."""
    _assert_startup_uses_original_deadline(tmp_path, monkeypatch, blocked_write=False)


def test_startup_write_has_the_same_absolute_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bootstrap write uses the deadline set before process creation."""
    _assert_startup_uses_original_deadline(tmp_path, monkeypatch, blocked_write=True)


def test_expired_request_write_terminates_the_broker_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired request write closes the group after ID registration."""
    module = _module()
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    process = factory._process
    killpg = module.os.killpg
    signals: list[int] = []

    def record_killpg(process_group: int, signal_number: int) -> None:
        signals.append(signal_number)
        killpg(process_group, signal_number)

    monkeypatch.setattr(module.os, "killpg", record_killpg)

    with pytest.raises(module.CodexAdapterAdmissionError, match="deadline"):
        process.request("factory", deadline=time.monotonic() - 1.0)

    assert module.signal.SIGTERM in signals


def test_partial_request_write_terminates_the_broker_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial request frame closes the group before another request."""
    module = _module()
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    process = factory._process
    assert process._process.stdin is not None
    control_descriptor = process._process.stdin.fileno()
    write = module.os.write
    killpg = module.os.killpg
    writes = 0
    signals: list[int] = []

    def partial_write(descriptor: int, value: Any) -> int:
        nonlocal writes
        if descriptor != control_descriptor:
            return write(descriptor, value)
        writes += 1
        if writes == 1:
            return 1
        raise OSError("partial frame")

    def record_killpg(process_group: int, signal_number: int) -> None:
        signals.append(signal_number)
        killpg(process_group, signal_number)

    monkeypatch.setattr(module.os, "write", partial_write)
    monkeypatch.setattr(module.os, "killpg", record_killpg)

    with pytest.raises(module.CodexAdapterAdmissionError, match="process failed"):
        process.request("factory")

    assert writes == 2
    assert module.signal.SIGTERM in signals


def test_bootstrap_bound_precedes_base64_allocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversized bootstrap fails before any file is base64 encoded."""
    module = _module()
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_MAX_FRAME_BYTES", 1, raising=False)
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )

    def reject_base64(_value: bytes) -> bytes:
        raise AssertionError("base64 allocation ran")

    monkeypatch.setattr(module.base64, "b64encode", reject_base64)

    with pytest.raises(module.CodexAdapterAdmissionError, match="bootstrap"):
        module._IsolatedAdapterProcess(tree, "example_adapter", "factory")


def test_outbound_json_bound_precedes_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversized outbound frame fails before JSON serialization."""
    module = _module()

    def reject_json(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("JSON serialization ran")

    monkeypatch.setattr(module.json, "dumps", reject_json)

    with pytest.raises(module.CodexAdapterAdmissionError, match="request"):
        module._bounded_json_frame({"value": "x" * 1024}, 32)


def test_startup_timeout_terminates_the_broker_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A startup timeout sends termination to the complete broker group."""
    module = _module()
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_STARTUP_SECONDS", 0.05, raising=False)
    killpg = module.os.killpg
    signals: list[int] = []

    def record_killpg(process_group: int, signal_number: int) -> None:
        signals.append(signal_number)
        killpg(process_group, signal_number)

    monkeypatch.setattr(module.os, "killpg", record_killpg)
    source = b"while True: pass\n"
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )

    with pytest.raises(module.CodexAdapterAdmissionError):
        module._default_importer(tree, "example_adapter", "factory")

    assert module.signal.SIGTERM in signals


def test_isolated_adapter_factory_has_an_absolute_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A factory response wait uses the original control deadline."""
    module = _module()
    now = [100.0]
    closed: list[bool] = []
    waits: list[float] = []
    process = module._IsolatedAdapterProcess.__new__(module._IsolatedAdapterProcess)
    process._condition = threading.Condition()
    process._next_request_id = 0
    process._used_request_ids = set()
    process._pending = {}
    process._responses = {}
    process._reader_error = None
    process._session_nonce = "a" * 64
    process.close = lambda: closed.append(True)

    def write(payload: dict[str, Any], *, deadline: float) -> None:
        assert payload["operation"] == "factory"
        assert payload["deadline"] == deadline == 105.0
        now[0] = 104.0

    def wait(*, timeout: float) -> None:
        waits.append(timeout)
        now[0] = 105.0

    process._write = write
    monkeypatch.setattr(process._condition, "wait", wait)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_CONTROL_SECONDS", 5.0)
    with pytest.raises(module.CodexAdapterAdmissionError, match="deadline"):
        process.request("factory")
    assert waits == [1.0]
    assert closed == [True]
    assert process._pending == {}


@pytest.mark.parametrize("operation", ["prepare", "invoke", "destroy"])
def test_each_isolated_adapter_request_has_an_absolute_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Each adapter operation enforces its terminal transport deadline."""
    module = _module()
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_CONTROL_SECONDS", 0.05, raising=False)
    prepare = "        while True: pass" if operation == "prepare" else "        return request"
    invoke = "        while True: pass" if operation == "invoke" else "        return prepared"
    destroy = "        while True: pass" if operation == "destroy" else "        return None"
    source = (
        "class Adapter:\n"
        "    adapter_distribution = 'example-adapter'\n"
        "    adapter_version = '1.0.0'\n"
        "    installed_tree_sha256 = 'a' * 64\n"
        f"    def prepare(self, request):\n{prepare}\n"
        f"    def invoke(self, prepared, auth_path):\n{invoke}\n"
        f"    def destroy(self, prepared):\n{destroy}\n"
        "def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    adapter = module._default_importer(tree, "example_adapter", "factory")()
    request = cast(Any, _isolation_request(tmp_path, max_output_bytes=32, deadline_seconds=0.15))
    policy = replace(
        request.policy,
        term_grace_seconds=0.01,
        kill_grace_seconds=0.01,
        pipe_close_grace_seconds=0.01,
        inventory_quiescence_seconds=0.005,
    )
    protocol = importlib.import_module("hephaestus.agents.codex_isolation")
    request = replace(request, policy=policy, policy_digest=protocol.canonical_sha256(policy))
    with pytest.raises(module.CodexAdapterAdmissionError, match="deadline"):
        if operation == "prepare":
            adapter.prepare(request)
        else:
            prepared = adapter.prepare(request)
            if operation == "invoke":
                adapter.invoke(prepared, "/private/auth.json")
            else:
                adapter.destroy(prepared)

    assert adapter._process._close_complete
    assert adapter._process._process.poll() is not None


def test_isolated_adapter_rejects_an_oversized_readiness_frame(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admission rejects readiness data above the fixed control limit."""
    module = _module()
    helper = (
        "import os, struct, sys\n"
        "descriptor = int(sys.argv[1])\n"
        "frame = b'x' * 200000\n"
        "os.write(descriptor, struct.pack('>I', len(frame)) + frame)\n"
    )
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_HELPER", helper)
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return 'locked'\n"},
    )

    with pytest.raises(module.CodexAdapterAdmissionError):
        module._default_importer(tree, "example_adapter", "factory")


def test_broker_rejects_extra_worker_readiness_header_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker accepts only the exact worker readiness header schema."""
    module = _module()
    helper = r"""
import json
import os
import struct
import sys

def read_exact(size):
    value = bytearray()
    while len(value) < size:
        value.extend(os.read(0, size - len(value)))
    return bytes(value)

size = struct.unpack(">I", read_exact(4))[0]
payload = json.loads(read_exact(size))
descriptor = int(sys.argv[1])
ready = json.dumps({"kind": "ready", "ok": True}, separators=(",", ":")).encode()
header = json.dumps(
    {"nonce": payload["startup_nonce"], "size": len(ready), "extra": True},
    separators=(",", ":"),
).encode()
os.write(descriptor, struct.pack(">I", len(header)) + header)
os.write(descriptor, struct.pack(">I", len(ready)) + ready)
"""
    monkeypatch.setattr(module, "_ISOLATED_ADAPTER_HELPER", helper)
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": b"def factory(): return None\n"},
    )

    with pytest.raises(module.CodexAdapterAdmissionError):
        module._default_importer(tree, "example_adapter", "factory")


@pytest.mark.parametrize("deadline", [math.nan, math.inf, -math.inf])
def test_broker_rejects_a_non_finite_request_deadline(deadline: float) -> None:
    """The broker rejects a non-finite deadline without host validation."""
    module = _module()
    worker_source = r"""
import json
import os
import struct
import sys
import time

def read_exact(size):
    value = bytearray()
    while len(value) < size:
        value.extend(os.read(0, size - len(value)))
    return bytes(value)

size = struct.unpack(">I", read_exact(4))[0]
payload = json.loads(read_exact(size))
descriptor = int(sys.argv[1])
ready = json.dumps({"kind": "ready", "ok": True}, separators=(",", ":")).encode()
header = json.dumps(
    {"nonce": payload["startup_nonce"], "size": len(ready)},
    separators=(",", ":"),
).encode()
os.write(descriptor, struct.pack(">I", len(header)) + header)
os.write(descriptor, struct.pack(">I", len(ready)) + ready)
while True:
    time.sleep(1)
"""
    session_nonce = "1" * 64
    initial = {
        "worker_source": worker_source,
        "startup_seconds": 1.0,
        "control_frame_bytes": 128 * 1024,
        "maximum_frame_bytes": 128 * 1024 * 1024,
        "session_nonce": session_nonce,
    }
    process = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", module._ISOLATED_ADAPTER_BROKER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    stdin = process.stdin

    def write_frame(value: object) -> None:
        frame = json.dumps(value, separators=(",", ":")).encode()
        stdin.write(struct.pack(">I", len(frame)) + frame)
        stdin.flush()

    try:
        write_frame(initial)
        reader = module._BoundedFrameReader(process.stdout.fileno())
        ready_header = json.loads(reader.read(128 * 1024, deadline=time.monotonic() + 1.0))
        reader.read(ready_header["size"], deadline=time.monotonic() + 1.0)
        write_frame(
            {
                "id": 0,
                "operation": "factory",
                "arguments": [],
                "max_frame_bytes": 128 * 1024,
                "deadline": deadline,
                "session_nonce": session_nonce,
            }
        )

        assert process.wait(timeout=1.0) != 0
    finally:
        if process.poll() is None:
            os.killpg(process.pid, module.signal.SIGKILL)
            process.wait(timeout=1.0)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.geteuid() == 0,
    reason="Linux non-root /proc permissions are required",
)
def test_linux_control_processes_disable_proc_fd_reopening(tmp_path: Path) -> None:
    """A same-UID process cannot reopen broker or worker control descriptors."""
    module = _module()
    worker_pid_path = tmp_path / "worker.pid"
    reopened_path = tmp_path / "reopened"
    source = (
        "import os\n"
        f"descriptor = os.open({str(worker_pid_path)!r}, "
        "os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600)\n"
        "os.write(descriptor, str(os.getpid()).encode())\n"
        "os.close(descriptor)\n"
        "def factory(): return None\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    worker_pid = int(worker_pid_path.read_text(encoding="utf-8"))
    broker_pid = factory._process._process.pid
    probe = (
        "import os, sys\n"
        "marker = sys.argv[1]\n"
        "for pid in sys.argv[2:]:\n"
        "    try:\n"
        "        descriptor = os.open(f'/proc/{pid}/fd/0', os.O_RDONLY | os.O_NONBLOCK)\n"
        "    except OSError:\n"
        "        continue\n"
        "    os.close(descriptor)\n"
        "    open(marker, 'wb').close()\n"
    )

    try:
        subprocess.run(
            [sys.executable, "-c", probe, str(reopened_path), str(broker_pid), str(worker_pid)],
            check=True,
        )
    finally:
        factory._close()

    assert not reopened_path.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux procfs is required")
def test_linux_pathlib_cannot_open_a_task_fd_alias(tmp_path: Path) -> None:
    """Pathlib cannot follow a current-task alias to worker stdin."""
    module = _module()
    source = (
        "import os\n"
        "import pathlib\n"
        "def factory():\n"
        "    try:\n"
        "        alias = pathlib.Path("
        "f'/proc/{os.getpid()}/task/{os.getpid()}/fd/0')\n"
        "        opened = alias.open('rb')\n"
        "    except PermissionError:\n"
        "        return 'locked'\n"
        "    opened.close()\n"
        "    return 'exposed'\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() == "locked"


def test_production_import_uses_held_verified_module_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A module-path replacement after verification cannot execute changed bytes."""
    lock, digest, payload = _deployment(tmp_path)
    module = _module()
    package = Path(payload["installed_tree_root"], "example_adapter", "__init__.py")
    replacement = tmp_path / "replacement.py"
    marker = tmp_path / "replacement-executed"
    replacement.write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).touch()\n"
        "def factory(): return 'changed'\n",
        encoding="utf-8",
    )
    replacement.chmod(0o600)

    def replace_after_verification(_lock: object) -> None:
        replacement.replace(package)

    sys.modules.pop("example_adapter", None)
    admitted = module._admit_codex_adapter(
        lock_path=lock,
        expected_sha256=digest,
        selected_entry_point="production",
        offline_verifier=replace_after_verification,
        host_platform="darwin",
        host_machine="arm64",
        virtualization_available=True,
    )

    assert admitted.factory() == "locked"
    assert not marker.exists()


def test_production_import_rejects_ambient_dependency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verified adapter code cannot execute a dependency from ambient paths."""
    lock, _, payload = _deployment(tmp_path)
    package = Path(payload["installed_tree_root"], "example_adapter", "__init__.py")
    package.write_text("import ambient_poison\ndef factory(): return ambient_poison.VALUE\n")
    digest = _refresh_installed_tree_lock(lock, payload)
    ambient = tmp_path / "ambient"
    marker = tmp_path / "ambient-executed"
    _regular(
        ambient / "ambient_poison.py",
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\nVALUE = 'ambient'\n".encode(),
    )
    monkeypatch.syspath_prepend(str(ambient))
    module = _module()
    sys.modules.pop("example_adapter", None)
    sys.modules.pop("ambient_poison", None)

    with pytest.raises(module.CodexAdapterAdmissionError, match="dependency"):
        module._admit_codex_adapter(
            lock_path=lock,
            expected_sha256=digest,
            selected_entry_point="production",
            offline_verifier=lambda _lock: None,
            host_platform="darwin",
            host_machine="arm64",
            virtualization_available=True,
        )

    assert not marker.exists()


@pytest.mark.parametrize("phase", ["import", "factory", "method"])
@pytest.mark.parametrize("loader", ["importlib", "builtins", "sys_modules"])
def test_verified_adapter_cannot_load_ambient_code_at_any_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    loader: str,
) -> None:
    """Adapter import capabilities cannot select code from ambient paths."""
    module = _module()
    marker = tmp_path / "ambient-executed"
    ambient = tmp_path / "ambient"
    _regular(
        ambient / "ambient_poison.py",
        (
            b"from pathlib import Path\n"
            b"def load(marker):\n"
            b"    Path(marker).touch()\n"
            b"    return 'ambient'\n"
        ),
    )
    monkeypatch.syspath_prepend(str(ambient))
    sys.modules.pop("ambient_poison", None)
    if loader == "importlib":
        action = (
            "import importlib\n"
            f"return importlib.import_module('ambient_poison').load({str(marker)!r})"
        )
    elif loader == "builtins":
        action = (
            f"import builtins\nreturn builtins.__import__('ambient_poison').load({str(marker)!r})"
        )
    else:
        ambient_module = importlib.import_module("ambient_poison")
        monkeypatch.setitem(sys.modules, "ambient_poison", ambient_module)
        action = f"import sys\nreturn sys.modules['ambient_poison'].load({str(marker)!r})"
    indented_action = "\n".join(f"    {line}" for line in action.splitlines())
    if phase == "import":
        source = f"def run():\n{indented_action}\nvalue = run()\ndef factory(): return value\n"
    elif phase == "factory":
        source = f"def factory():\n{indented_action}\n"
    else:
        source = (
            "class Adapter:\n"
            "    adapter_distribution = 'example-adapter'\n"
            "    adapter_version = '1.0.0'\n"
            "    installed_tree_sha256 = 'a' * 64\n"
            "    def prepare(self, request):\n"
            + "\n".join(f"    {line}" for line in indented_action.splitlines())
            + "\n    def invoke(self, prepared, auth_path): return prepared\n"
            + "    def destroy(self, prepared): return None\n"
            + "\ndef factory(): return Adapter()\n"
        )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    if phase == "import" or loader == "builtins":
        with pytest.raises(module.CodexAdapterAdmissionError):
            module._default_importer(tree, "example_adapter", "factory")
    else:
        factory = module._default_importer(tree, "example_adapter", "factory")
        with pytest.raises(module.CodexAdapterAdmissionError):
            adapter = factory()
            if phase == "method":
                adapter.prepare(None)

    assert not marker.exists()


def test_verified_adapter_cannot_use_a_direct_ambient_source_loader(
    tmp_path: Path,
) -> None:
    """A direct importlib file loader cannot execute an ambient source file."""
    module = _module()
    marker = tmp_path / "direct-loader-executed"
    ambient = _regular(
        tmp_path / "ambient_dynamic.py",
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n".encode(),
    )
    source = (
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('ambient_dynamic', {str(ambient)!r})\n"
        "loaded = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(loaded)\n"
        "def factory(): return loaded\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    with pytest.raises(module.CodexAdapterAdmissionError):
        module._default_importer(tree, "example_adapter", "factory")

    assert not marker.exists()


def test_verified_adapter_cannot_select_a_stdlib_named_ambient_shadow(
    tmp_path: Path,
) -> None:
    """A changed module path cannot select an ambient stdlib-name shadow."""
    module = _module()
    marker = tmp_path / "stdlib-shadow-executed"
    ambient = tmp_path / "ambient"
    _regular(
        ambient / "fractions.py",
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n".encode(),
    )
    source = (
        "import sys\n"
        f"sys.path.insert(0, {str(ambient)!r})\n"
        "import fractions\n"
        "def factory(): return fractions\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    with pytest.raises(module.CodexAdapterAdmissionError):
        module._default_importer(tree, "example_adapter", "factory")

    assert not marker.exists()


@pytest.mark.parametrize("phase", ["import", "factory", "method"])
@pytest.mark.parametrize(
    ("exposure", "action"),
    (
        (
            "module_sys_registry",
            "import os\nos.sys.modules['ambient_escape'] = os",
        ),
        (
            "module_sys_finder",
            "import os\nos.sys.meta_path.insert(0, object())",
        ),
        (
            "module_sys_path",
            "import os\nos.sys.path.insert(0, '/ambient')",
        ),
        ("module_builtins", "import os\n_ = os.__builtins__['__import__']"),
        ("module_spec_loader", "import pathlib\n_ = pathlib.__spec__.loader"),
        ("module_loader", "import pathlib\n_ = pathlib.__loader__"),
        ("nested_module", "import json\n_ = json.scanner.__loader__"),
        (
            "function_globals",
            "import dataclasses\ndataclasses.fields.__globals__['sys'].path.insert(0, '/ambient')",
        ),
    ),
)
def test_permitted_library_objects_have_a_transitive_closed_view(
    tmp_path: Path,
    phase: str,
    exposure: str,
    action: str,
) -> None:
    """A permitted library cannot expose unrestricted import state."""
    module = _module()
    action = f"{action}\nreturn 'escaped'"
    indented_action = "\n".join(f"    {line}" for line in action.splitlines())
    if phase == "import":
        source = f"def run():\n{indented_action}\nvalue = run()\ndef factory(): return value\n"
    elif phase == "factory":
        source = f"def factory():\n{indented_action}\n"
    else:
        source = (
            "class Adapter:\n"
            "    adapter_distribution = 'example-adapter'\n"
            "    adapter_version = '1.0.0'\n"
            "    installed_tree_sha256 = 'a' * 64\n"
            "    def prepare(self, request):\n"
            + "\n".join(f"    {line}" for line in indented_action.splitlines())
            + "\n    def invoke(self, prepared, auth_path): return prepared\n"
            + "    def destroy(self, prepared): return None\n"
            + "\ndef factory(): return Adapter()\n"
        )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    static_rejection = exposure not in {"module_sys_registry", "module_sys_path"}
    if phase == "import" or static_rejection:
        with pytest.raises(module.CodexAdapterAdmissionError):
            module._default_importer(tree, "example_adapter", "factory")
    else:
        factory = module._default_importer(tree, "example_adapter", "factory")
        with pytest.raises(module.CodexAdapterAdmissionError):
            adapter = factory()
            if phase == "method":
                adapter.prepare(None)


@pytest.mark.parametrize("phase", ["import", "factory", "method"])
@pytest.mark.parametrize(
    "action",
    (
        "import os\nreturn object.__getattribute__(os, '_target')",
        "import os\nreturn type(os).__mro__",
        "return ().__class__.__base__.__subclasses__()",
        "import os\nreturn getattr(os, '_target')",
        "import pathlib\nreturn pathlib.Path.__call__.__self__",
    ),
)
def test_adapter_object_introspection_cannot_recover_capability_targets(
    tmp_path: Path,
    phase: str,
    action: str,
) -> None:
    """Adapter code cannot recover a real object from one capability."""
    module = _module()
    indented_action = "\n".join(f"    {line}" for line in action.splitlines())
    if phase == "import":
        source = f"def run():\n{indented_action}\nvalue = run()\ndef factory(): return value\n"
    elif phase == "factory":
        source = f"def factory():\n{indented_action}\n"
    else:
        source = (
            "class Adapter:\n"
            "    adapter_distribution = 'example-adapter'\n"
            "    adapter_version = '1.0.0'\n"
            "    installed_tree_sha256 = 'a' * 64\n"
            "    def prepare(self, request):\n"
            + "\n".join(f"    {line}" for line in indented_action.splitlines())
            + "\n    def invoke(self, prepared, auth_path): return prepared\n"
            + "    def destroy(self, prepared): return None\n"
            + "\ndef factory(): return Adapter()\n"
        )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    with pytest.raises(
        module.CodexAdapterAdmissionError,
        match="closed capability surface",
    ):
        module._default_importer(tree, "example_adapter", "factory")


@pytest.mark.parametrize("phase", ["import", "factory", "method"])
def test_adapter_cannot_inherit_an_unexported_capability_surface(
    tmp_path: Path,
    phase: str,
) -> None:
    """A capability class cannot expose inherited ambient methods."""
    module = _module()
    assert "def __mro_entries__" not in module._ISOLATED_ADAPTER_HELPER
    ambient = tmp_path / "ambient.txt"
    ambient.write_text("ambient data", encoding="utf-8")
    action = (
        "import pathlib\n"
        "class AmbientPath(pathlib.PosixPath): pass\n"
        f"return AmbientPath({str(ambient)!r}).read_text()"
    )
    indented_action = "\n".join(f"    {line}" for line in action.splitlines())
    if phase == "import":
        source = f"def run():\n{indented_action}\nvalue = run()\ndef factory(): return value\n"
    elif phase == "factory":
        source = f"def factory():\n{indented_action}\n"
    else:
        source = (
            "class Adapter:\n"
            "    adapter_distribution = 'example-adapter'\n"
            "    adapter_version = '1.0.0'\n"
            "    installed_tree_sha256 = 'a' * 64\n"
            "    def prepare(self, request):\n"
            + "\n".join(f"    {line}" for line in indented_action.splitlines())
            + "\n    def invoke(self, prepared, auth_path): return prepared\n"
            + "    def destroy(self, prepared): return None\n"
            + "\ndef factory(): return Adapter()\n"
        )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    if phase == "import":
        with pytest.raises(module.CodexAdapterAdmissionError):
            module._default_importer(tree, "example_adapter", "factory")
    else:
        factory = module._default_importer(tree, "example_adapter", "factory")
        with pytest.raises(module.CodexAdapterAdmissionError):
            adapter = factory()
            if phase == "method":
                adapter.prepare(None)


@pytest.mark.parametrize("phase", ["import", "factory", "method"])
@pytest.mark.parametrize("callback_surface", ["Thread", "Timer"])
def test_callback_capability_does_not_receive_a_raw_exported_class(
    tmp_path: Path,
    phase: str,
    callback_surface: str,
) -> None:
    """A thread callback cannot receive a raw capability class."""
    module = _module()
    ambient = tmp_path / "ambient.txt"
    ambient.write_text("ambient data", encoding="utf-8")
    marker = tmp_path / f"{phase}-{callback_surface}-callback-escape"
    callback_ran = tmp_path / f"{phase}-{callback_surface}-callback-ran"
    prefix = (
        "import os\n"
        "import pathlib\n"
        "import threading\n"
        "def capture(path_type):\n"
        f"    descriptor = os.open({str(callback_ran)!r}, "
        "os.O_WRONLY | os.O_CREAT, 0o600)\n"
        "    os.close(descriptor)\n"
        "    class AmbientPath(path_type): pass\n"
        f"    AmbientPath({str(marker)!r}).write_text("
        f"AmbientPath({str(ambient)!r}).read_text())\n"
    )
    if callback_surface == "Thread":
        action = "threading.Thread(target=capture, args=(pathlib.PosixPath,)).run()"
    else:
        action = "threading.Timer(0, capture, args=(pathlib.PosixPath,)).run()"
    if phase == "import":
        source = prefix + f"{action}\ndef factory(): return None\n"
    elif phase == "factory":
        source = prefix + f"def factory():\n    {action}\n    return None\n"
    else:
        source = (
            prefix
            + "class Adapter:\n"
            + "    adapter_distribution = 'example-adapter'\n"
            + "    adapter_version = '1.0.0'\n"
            + "    installed_tree_sha256 = 'a' * 64\n"
            + f"    def prepare(self, request):\n        {action}\n        return request\n"
            + "    def invoke(self, prepared, auth_path): return prepared\n"
            + "    def destroy(self, prepared): return None\n"
            + "def factory(): return Adapter()\n"
        )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    try:
        factory = module._default_importer(tree, "example_adapter", "factory")
        if phase == "factory":
            factory()
        elif phase == "method":
            factory().prepare(None)
    except module.CodexAdapterAdmissionError:
        pass

    assert callback_ran.exists()
    assert not marker.exists()


def test_signal_callback_receives_a_closed_frame(
    tmp_path: Path,
) -> None:
    """A main-thread signal callback receives one closed frame."""
    module = _module()
    marker = tmp_path / "signal-callback-escape"
    callback_ran = tmp_path / "signal-callback-ran"
    prefix = (
        "import os\n"
        "import signal\n"
        "def capture(_signum, frame):\n"
        f"    descriptor = os.open({str(callback_ran)!r}, "
        "os.O_WRONLY | os.O_CREAT, 0o600)\n"
        "    os.close(descriptor)\n"
        "    while frame is not None:\n"
        "        try:\n"
        "            frame_globals = frame.f_globals\n"
        "        except AttributeError:\n"
        "            return\n"
        "        if 'capability_targets' in frame_globals:\n"
        f"            descriptor = os.open({str(marker)!r}, "
        "os.O_WRONLY | os.O_CREAT, 0o600)\n"
        "            os.close(descriptor)\n"
        "            return\n"
        "        frame = frame.f_back\n"
        "signal.signal(signal.SIGTERM, capture)\n"
    )
    action = "os.kill(os.getpid(), signal.SIGTERM)"
    source = prefix + f"{action}\ndef factory(): return None\n"
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() is None
    assert callback_ran.exists()
    assert not marker.exists()


def test_adapter_can_use_an_audited_standard_library_capability(tmp_path: Path) -> None:
    """An allowlisted standard-library function returns only copied data."""
    module = _module()
    source = (
        b"import json\n"
        b"def factory():\n"
        b"    return json.loads(json.dumps({'status': 'locked'}))['status']\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )

    factory = module._default_importer(tree, "example_adapter", "factory")

    assert factory() == "locked"


@pytest.mark.parametrize("phase", ["import", "factory", "method"])
@pytest.mark.parametrize(
    "builtin_name",
    (
        "breakpoint",
        "compile",
        "delattr",
        "dir",
        "eval",
        "exec",
        "getattr",
        "globals",
        "hasattr",
        "help",
        "input",
        "locals",
        "object",
        "open",
        "setattr",
        "type",
        "vars",
    ),
)
def test_adapter_builtin_capability_is_an_explicit_allowlist(
    tmp_path: Path,
    phase: str,
    builtin_name: str,
) -> None:
    """A sensitive builtin is absent during each adapter execution phase."""
    module = _module()
    action = f"import builtins\nreturn builtins.{builtin_name}"
    indented_action = "\n".join(f"    {line}" for line in action.splitlines())
    if phase == "import":
        source = f"def run():\n{indented_action}\nvalue = run()\ndef factory(): return value\n"
    elif phase == "factory":
        source = f"def factory():\n{indented_action}\n"
    else:
        source = (
            "class Adapter:\n"
            "    adapter_distribution = 'example-adapter'\n"
            "    adapter_version = '1.0.0'\n"
            "    installed_tree_sha256 = 'a' * 64\n"
            "    def prepare(self, request):\n"
            + "\n".join(f"    {line}" for line in indented_action.splitlines())
            + "\n    def invoke(self, prepared, auth_path): return prepared\n"
            + "    def destroy(self, prepared): return None\n"
            + "\ndef factory(): return Adapter()\n"
        )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )

    if phase == "import":
        with pytest.raises(module.CodexAdapterAdmissionError):
            module._default_importer(tree, "example_adapter", "factory")
    else:
        factory = module._default_importer(tree, "example_adapter", "factory")
        with pytest.raises(module.CodexAdapterAdmissionError):
            adapter = factory()
            if phase == "method":
                adapter.prepare(None)


def test_isolated_adapter_preserves_version_1_protocol_values(tmp_path: Path) -> None:
    """The helper keeps version-1 records across all adapter operations."""
    module = _module()
    source = (
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request): return request\n"
        b"    def invoke(self, prepared, auth_path): return prepared\n"
        b"    def destroy(self, prepared): return None\n"
        b"def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    assert factory.codex_isolation_api_version == 1
    adapter = factory()
    protocol = importlib.import_module("hephaestus.agents.codex_isolation")
    record = protocol.CodexDescendantInventoryV1(
        schema_version=1,
        sequence=0,
        monotonic_timestamp=0.0,
        complete=True,
        descendants=(),
        cgroup_populated=False,
    )

    assert adapter.adapter_distribution == "example-adapter"
    assert adapter.adapter_version == "1.0.0"
    assert adapter.installed_tree_sha256 == "a" * 64
    prepared = adapter.prepare(record)
    assert prepared == record
    assert adapter.invoke(prepared, "/private/auth.json") == record
    assert adapter.destroy(prepared) is None


def test_isolated_adapter_rejects_output_just_above_the_request_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invocation frame cannot retain output above its request policy."""
    module = _module()
    source = (
        b"from hephaestus.agents.codex_isolation import CodexIsolationResultV1\n"
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request): return request\n"
        b"    def invoke(self, prepared, auth_path):\n"
        b"        del auth_path\n"
        b"        return CodexIsolationResultV1(\n"
        b"            schema_version=1, adapter_identity='production-v1',\n"
        b"            adapter_version='1.0.0', request_nonce='a' * 64,\n"
        b"            request_digest='1' * 64, guest_boot_nonce='2' * 64,\n"
        b"            prepared_record_digest='3' * 64, exit_status=0,\n"
        b"            output='x' * (prepared.policy.max_output_bytes + 1),\n"
        b"            error_code=None, term_sent=False, term_timestamp=0.0,\n"
        b"            kill_sent=False, kill_timestamp=0.0, pipes_closed=True,\n"
        b"            pipe_close_timestamp=0.0, inventories=(),\n"
        b"            policy_digest='4' * 64, executable_digest='5' * 64,\n"
        b"            git_receipt_digest='6' * 64, session_identity_digest='7' * 64,\n"
        b"        )\n"
        b"    def destroy(self, prepared): return None\n"
        b"def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    adapter = module._default_importer(tree, "example_adapter", "factory")()
    request = _isolation_request(tmp_path, max_output_bytes=32)
    prepared = adapter.prepare(request)
    decoded = False
    decode = module._decode_adapter_value

    def record_decode(value: object) -> object:
        nonlocal decoded
        decoded = True
        return decode(value)

    monkeypatch.setattr(module, "_decode_adapter_value", record_decode)

    with pytest.raises(module.CodexAdapterAdmissionError, match="output"):
        adapter.invoke(prepared, "/private/auth.json")

    assert not decoded


def test_isolated_adapter_retains_unencodable_prepare_for_one_opaque_cleanup(
    tmp_path: Path,
) -> None:
    """The helper retains an unencodable prepared guest for one cleanup."""
    module = _module()
    source = (
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request):\n"
        b"        del request\n"
        b"        return self\n"
        b"    def invoke(self, prepared, auth_path):\n"
        b"        raise AssertionError('invoke must not run')\n"
        b"    def destroy(self, prepared):\n"
        b"        if prepared is not self: raise AssertionError('raw guest was replaced')\n"
        b"def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    adapter = module._default_importer(tree, "example_adapter", "factory")()
    cleanup_error_type = importlib.import_module(
        "hephaestus.agents.codex_isolation"
    )._CodexPrepareCleanupError

    with pytest.raises(cleanup_error_type) as raised:
        adapter.prepare(None)

    cleanup = raised.value.claim_cleanup()
    assert cleanup is not None
    assert cleanup() is None
    assert raised.value.claim_cleanup() is None


def test_late_unencodable_isolated_prepare_has_one_host_cleanup_control(
    tmp_path: Path,
) -> None:
    """A late unsupported helper result has one bounded host cleanup control."""
    from hephaestus.agents import runtime as agent_runtime

    module = _module()
    source = (
        b"import time\n"
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request):\n"
        b"        del request\n"
        b"        time.sleep(0.04)\n"
        b"        return self\n"
        b"    def invoke(self, prepared, auth_path):\n"
        b"        raise AssertionError('invoke must not run')\n"
        b"    def destroy(self, prepared):\n"
        b"        if prepared is not self: raise AssertionError('raw guest was replaced')\n"
        b"def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    adapter = module._default_importer(tree, "example_adapter", "factory")()
    controls: list[str] = []
    write = adapter._process._write

    def capture_control(payload: object, *, deadline: float) -> None:
        if isinstance(payload, dict) and isinstance(payload.get("operation"), str):
            controls.append(payload["operation"])
        write(payload, deadline=deadline)

    adapter._process._write = capture_control
    request = SimpleNamespace(
        monotonic_deadline=time.monotonic() + 0.01,
        policy=SimpleNamespace(
            term_grace_seconds=0.05,
            kill_grace_seconds=0.05,
            pipe_close_grace_seconds=0.05,
            inventory_quiescence_seconds=0.01,
        ),
    )
    active = agent_runtime._start_codex_adapter_call(lambda: adapter.prepare(None))

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_inventory_uncertain",
    ):
        agent_runtime._complete_timed_out_codex_call(
            adapter=adapter,
            request=cast(Any, request),
            active_call=active,
            prepared=None,
        )
    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_inventory_uncertain",
    ):
        agent_runtime._complete_timed_out_codex_call(
            adapter=adapter,
            request=cast(Any, request),
            active_call=active,
            prepared=None,
        )

    assert controls.count("prepare") == 1
    assert controls.count("destroy_prepared") == 1
    assert "invoke_prepared" not in controls


@pytest.mark.parametrize("late_operation", ["prepare", "invoke_prepared"])
def test_isolated_adapter_retains_control_after_provider_deadline(
    tmp_path: Path,
    late_operation: str,
) -> None:
    """The transport permits terminal cleanup after the provider deadline."""
    module = _module()
    request = cast(Any, _isolation_request(tmp_path, max_output_bytes=32))
    provider_deadline = request.monotonic_deadline
    transport_deadline = provider_deadline + (
        request.policy.term_grace_seconds
        + request.policy.kill_grace_seconds
        + request.policy.pipe_close_grace_seconds
        + 2 * request.policy.inventory_quiescence_seconds
    )
    operations: list[str] = []

    class Transport:
        def request(self, operation: str, *arguments: object, **kwargs: Any) -> dict[str, Any]:
            operations.append(operation)
            if operation in {"prepare", "invoke_prepared"}:
                assert kwargs["deadline"] == transport_deadline
            if operation == late_operation:
                # The provider stops at its deadline; its terminal reply arrives later.
                observed_reply_time = provider_deadline + 0.001
                if kwargs["deadline"] <= observed_reply_time:
                    raise module.CodexAdapterAdmissionError("transport expired before cleanup")
            if operation == "prepare":
                assert arguments == (request,)
                return {
                    "ok": True,
                    "cleanup_handle": "held-guest",
                    "value": module._encode_adapter_value(request),
                }
            if operation == "invoke_prepared":
                assert kwargs["cleanup_handle"] == "held-guest"
                return {"ok": True, "value": module._encode_adapter_value(request)}
            assert operation == "destroy_prepared"
            assert kwargs["cleanup_handle"] == "held-guest"
            return {"ok": True, "value": module._encode_adapter_value(None)}

        def close(self) -> None:
            pass

    adapter = module._IsolatedAdapter(
        Transport(),
        adapter_distribution="example-adapter",
        adapter_version="1.0.0",
        installed_tree_sha256="a" * 64,
    )
    prepared = adapter.prepare(request)
    result = adapter.invoke(prepared, "/private/auth.json")
    adapter.destroy(prepared)

    assert result.monotonic_deadline == provider_deadline
    assert operations == ["prepare", "invoke_prepared", "destroy_prepared"]


@pytest.mark.parametrize("delayed_dispatch", [False, True], ids=["normal", "delayed-guest-entry"])
def test_isolated_adapter_destroy_interrupts_one_blocked_invoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delayed_dispatch: bool
) -> None:
    """The helper processes terminal control while one invocation is active."""
    module = _module()
    source = (
        b"import threading\n"
        b"released = threading.Event()\n"
        b"entered = threading.Event()\n"
        b"class Adapter:\n"
        b"    adapter_distribution = 'example-adapter'\n"
        b"    adapter_version = '1.0.0'\n"
        b"    installed_tree_sha256 = 'a' * 64\n"
        b"    def prepare(self, request):\n"
        b"        if request == 'wait-for-entry':\n"
        b"            if not entered.wait(5.0): raise RuntimeError('invoke did not run')\n"
        b"            return 'guest-entered'\n"
        b"        return request\n"
        b"    def invoke(self, prepared, auth_path):\n"
        b"        del auth_path\n"
        b"        entered.set()\n"
        b"        if not released.wait(5.0): raise RuntimeError('destroy did not run')\n"
        b"        return prepared\n"
        b"    def destroy(self, prepared):\n"
        b"        if prepared == 'guest-entered': return\n"
        b"        del prepared\n"
        b"        if not entered.wait(5.0): raise RuntimeError('invoke did not run')\n"
        b"        released.set()\n"
        b"def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    adapter = factory()
    outcome: list[object] = []
    errors: list[BaseException] = []
    readiness_handles: list[object] = []
    prepared = adapter.prepare("prepared")
    primary_handle = adapter._claim_prepared_handle(prepared, remove=False)[0]
    invoke_held = threading.Event()
    allow_invoke = threading.Event()
    control_requested = threading.Event()
    readiness_requested = threading.Event()
    guest_acknowledged = threading.Event()
    primary_destroy_sent = threading.Event()
    original_write = adapter._process._write

    def observe_write(value: Any, *, deadline: float) -> None:
        operation = value.get("operation")
        if operation == "invoke_prepared" and delayed_dispatch:
            invoke_held.set()
            assert allow_invoke.wait(5), "Invocation dispatch was not released"
        if operation == "prepare":
            readiness_requested.set()
            control_requested.set()
        if operation == "destroy_prepared" and value.get("cleanup_handle") == primary_handle:
            primary_destroy_sent.set()
            control_requested.set()
        original_write(value, deadline=deadline)

    monkeypatch.setattr(adapter._process, "_write", observe_write)

    def invoke_adapter() -> None:
        try:
            outcome.append(adapter.invoke(prepared, "/private/auth.json"))
        except BaseException as exc:
            errors.append(exc)

    def destroy_after_entry() -> None:
        try:
            readiness = adapter.prepare("wait-for-entry")
            readiness_handles.append(readiness)
            assert readiness == "guest-entered"
            guest_acknowledged.set()
            adapter.destroy(prepared)
            adapter.destroy(readiness)
            readiness_handles.remove(readiness)
        except BaseException as exc:
            errors.append(exc)

    invoke = threading.Thread(target=invoke_adapter, daemon=True)
    controller = threading.Thread(target=destroy_after_entry, daemon=True)
    started: list[threading.Thread] = []
    try:
        invoke.start()
        started.append(invoke)
        if delayed_dispatch:
            assert invoke_held.wait(5), "Invocation did not reach the dispatch gate"
        controller.start()
        started.append(controller)
        if delayed_dispatch:
            assert control_requested.wait(5), "The controller did not request readiness"
            assert readiness_requested.is_set(), "Destruction bypassed guest readiness"
            assert not guest_acknowledged.is_set()
            assert not primary_destroy_sent.is_set()
            allow_invoke.set()
        invoke.join(timeout=5)
        controller.join(timeout=5)
        assert not invoke.is_alive()
        assert not controller.is_alive()
        assert not errors
        assert guest_acknowledged.is_set()
        assert primary_destroy_sent.is_set()
        assert not readiness_handles
        assert outcome == ["prepared"]
    finally:
        allow_invoke.set()
        adapter._close()
        for thread in started:
            thread.join(timeout=5)


def test_retained_sigstore_fixture_verifies_offline_and_rejects_tampering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real Sigstore verifier uses retained evidence without the network."""
    module = _module()
    artifact = _sigstore_fixture("bundle_v3.txt.b64")
    bundle = _sigstore_fixture("bundle_v3.txt.sigstore.b64")
    trusted_root = _sigstore_fixture("staging-trusted-root.json.b64")

    def deny_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("offline Sigstore verification used the network")

    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    verified_bundle, _ = module._verify_retained_sigstore(
        artifact=artifact,
        bundle_bytes=bundle,
        trusted_root_bytes=trusted_root,
        identity="william@yossarian.net",
        issuer="https://github.com/login/oauth",
    )

    assert verified_bundle.log_entry._inner.log_index == 25_915_956
    for changed_artifact, changed_bundle, changed_root in (
        (artifact + b"tampered", bundle, trusted_root),
        (artifact, bundle.replace(b'"signature": "', b'"signature": "AA', 1), trusted_root),
        (artifact, bundle, trusted_root.replace(b'"keyId": "', b'"keyId": "AA', 1)),
    ):
        with pytest.raises(module.CodexAdapterAdmissionError, match="Sigstore"):
            module._verify_retained_sigstore(
                artifact=changed_artifact,
                bundle_bytes=changed_bundle,
                trusted_root_bytes=changed_root,
                identity="william@yossarian.net",
                issuer="https://github.com/login/oauth",
            )


def test_installed_wheel_tree_mismatch_fails_before_adapter_import(tmp_path: Path) -> None:
    """Changed installed bytes fail before external adapter code can load."""
    lock, digest, payload = _deployment(tmp_path)
    Path(payload["installed_tree_root"], "example_adapter", "__init__.py").write_text(
        "factory = None\n", encoding="utf-8"
    )
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="installed tree"):
        _admit(module, lock, digest)


def test_guest_image_digest_mismatch_fails_before_adapter_import(tmp_path: Path) -> None:
    """A changed guest image fails before external adapter code can load."""
    lock, digest, payload = _deployment(tmp_path)
    Path(payload["guest_image_path"]).write_bytes(b"changed")
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="guest image"):
        _admit(module, lock, digest)


@pytest.mark.parametrize("field", ["codex_archive_path", "sigstore_bundle_path"])
def test_codex_archive_or_sigstore_digest_mismatch_fails_before_adapter_import(
    tmp_path: Path, field: str
) -> None:
    """Changed Codex release evidence fails before adapter import."""
    lock, digest, payload = _deployment(tmp_path)
    Path(payload[field]).write_bytes(b"changed")
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="Codex release artifact"):
        _admit(module, lock, digest)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("oidc_issuer", "https://issuer.invalid"),
        ("workflow_certificate_identity", "https://identity.invalid"),
        ("fulcio_certificate_issuer", "untrusted"),
    ],
)
def test_oidc_issuer_or_certificate_identity_mismatch_fails_before_adapter_import(
    tmp_path: Path, field: str, value: str
) -> None:
    """A different release identity fails before adapter import."""
    lock, _, payload = _deployment(tmp_path)
    payload[field] = value
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="certificate identity"):
        _admit(module, lock, _sha256(lock))


@pytest.mark.parametrize("field", ["trusted_root_path", "rekor_checkpoint_path"])
def test_trust_root_or_rekor_mismatch_fails_before_adapter_import(
    tmp_path: Path, field: str
) -> None:
    """Changed offline trust evidence fails before adapter import."""
    lock, digest, payload = _deployment(tmp_path)
    Path(payload[field]).write_bytes(b"changed")
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="offline trust artifact"):
        _admit(module, lock, digest)


def test_rekor_evidence_is_bound_to_bundle_and_trusted_root(tmp_path: Path) -> None:
    """Retained Rekor bytes must equal the verified bundle and root values."""
    lock_path, _, _ = _deployment(tmp_path)
    module = _module()
    lock = module.CodexAdapterDeploymentLockV1.from_bytes(lock_path.read_bytes())
    proof_value = {
        "checkpoint": {"envelope": "checkpoint"},
        "hashes": [],
        "logIndex": "1",
        "rootHash": "cm9vdA==",
        "treeSize": "2",
    }

    class Proof:
        checkpoint = SimpleNamespace(envelope="checkpoint")

        @staticmethod
        def to_json() -> str:
            return json.dumps(proof_value)

    entry = SimpleNamespace(
        inclusion_proof=Proof(),
        integrated_time=1,
        log_id=SimpleNamespace(key_id=bytes.fromhex(lock.rekor_log_id)),
        log_index=1,
    )
    bundle = SimpleNamespace(log_entry=SimpleNamespace(_inner=entry))
    trusted_root = SimpleNamespace(
        _inner=SimpleNamespace(
            tlogs=[
                SimpleNamespace(
                    log_id=SimpleNamespace(key_id=bytes.fromhex(lock.rekor_log_id)),
                    public_key=SimpleNamespace(raw_bytes=b"rekor key"),
                )
            ]
        )
    )

    module._validate_locked_rekor_evidence(
        lock,
        bundle=bundle,
        trusted_root=trusted_root,
        public_key_bytes=b"rekor key",
        checkpoint_bytes=b"checkpoint",
        inclusion_proof_bytes=_canonical(proof_value),
    )

    with pytest.raises(module.CodexAdapterAdmissionError, match="Rekor evidence"):
        module._validate_locked_rekor_evidence(
            lock,
            bundle=bundle,
            trusted_root=trusted_root,
            public_key_bytes=b"different key",
            checkpoint_bytes=b"checkpoint",
            inclusion_proof_bytes=_canonical(proof_value),
        )


def _v2_deployment(
    tmp_path: Path,
    *,
    version_output: str = "codex-cli 0.172.0",
    executable_bytes: bytes | None = None,
) -> tuple[Path, str, dict[str, Any]]:
    """Build one V2 Linux host-Codex deployment without downloaded artifacts."""
    root = tmp_path / "offline-v2"
    root.mkdir(mode=0o700)
    installed = root / "installed"
    _regular(
        installed / "example_adapter" / "__init__.py",
        b"def factory():\n    return 'locked'\n",
    )
    _regular(
        installed / "example_adapter-1.0.dist-info" / "METADATA",
        b"Name: example-adapter\nVersion: 1.0\n",
    )
    _regular(
        installed / "example_adapter-1.0.dist-info" / "entry_points.txt",
        b"[hephaestus.agent_isolation_adapters]\nproduction = example_adapter:factory\n",
    )
    _regular(
        installed / "example_adapter-1.0.dist-info" / "RECORD",
        (
            b"example_adapter/__init__.py,,\n"
            b"example_adapter-1.0.dist-info/METADATA,,\n"
            b"example_adapter-1.0.dist-info/entry_points.txt,,\n"
            b"example_adapter-1.0.dist-info/RECORD,,\n"
        ),
    )
    wheel = _regular(root / "example_adapter-1.0-py3-none-any.whl", b"wheel")
    executable_data = (
        executable_bytes
        if executable_bytes is not None
        else b"\x7fELF\x02\x01" + b"\0" * 12 + b"\x3e\0" + b"\0" * 44
    )
    executable = _regular(root / "codex", executable_data)
    manifest = []
    for path in sorted(
        (item for item in installed.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(installed).as_posix(),
    ):
        manifest.append(
            {
                "path": path.relative_to(installed).as_posix(),
                "sha256": _sha256(path),
                "size": path.stat().st_size,
                "mode": path.stat().st_mode & 0o777,
            }
        )
    payload: dict[str, Any] = {
        "schema_version": 2,
        "adapter_distribution": "example-adapter",
        "adapter_version": "1.0",
        "deployment_lock_version": 2,
        "wheel_path": str(wheel),
        "wheel_sha256": _sha256(wheel),
        "wheel_tags": ["py3", "none", "any"],
        "installed_tree_root": str(installed),
        "installed_tree_manifest": manifest,
        "installed_tree_sha256": hashlib.sha256(_canonical(manifest)).hexdigest(),
        "entry_point_group": "hephaestus.agent_isolation_adapters",
        "entry_point_name": "production",
        "entry_point_module": "example_adapter",
        "entry_point_factory": "factory",
        "adapter_api_version": 1,
        "request_schema_version": 1,
        "prepared_schema_version": 1,
        "result_schema_version": 1,
        "guest_image_sha256": "f" * 64,
        "guest_image_platform": "x86_64-linux",
        "codex_target": "x86_64-unknown-linux-musl",
        "codex_version_output": version_output,
        "codex_executable_size": executable.stat().st_size,
        "extracted_elf_path": str(executable),
        "extracted_elf_sha256": _sha256(executable),
    }
    lock = root / "deployment-lock.json"
    lock.write_bytes(_canonical(payload))
    lock.chmod(0o600)
    return lock, _sha256(lock), payload


def _v2_admit(module: Any, lock: Path, digest: str, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "lock_path": lock,
        "expected_sha256": digest,
        "selected_entry_point": "production",
        "offline_verifier": lambda _lock: None,
        "importer": lambda _root, _module, _factory: object(),
        "host_platform": "linux",
        "host_machine": "x86_64",
        "virtualization_available": False,
        "podman_available": True,
    }
    kwargs.update(overrides)
    return module._admit_codex_adapter(**kwargs)


def test_production_admission_parses_the_version_2_lock(tmp_path: Path) -> None:
    """Production admission returns the accepted Linux x86_64 V2 lock."""
    lock, digest, _payload = _v2_deployment(tmp_path)
    module = _module()

    admitted = _v2_admit(module, lock, digest)

    assert type(admitted.lock) is module.CodexAdapterDeploymentLockV2
    assert admitted.lock.schema_version == 2
    assert admitted.lock.codex_target == "x86_64-unknown-linux-musl"


def test_v2_admission_rejects_a_darwin_host(tmp_path: Path) -> None:
    """A Linux V2 lock is not admitted on a macOS host."""
    lock, digest, _payload = _v2_deployment(tmp_path)
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="not admitted"):
        _v2_admit(
            module,
            lock,
            digest,
            host_platform="darwin",
            host_machine="arm64",
            virtualization_available=True,
            podman_available=False,
        )


def test_v2_admission_rejects_an_unsupported_host_machine(tmp_path: Path) -> None:
    """A Linux V2 lock is not admitted on a non-x86_64 host machine."""
    lock, digest, _payload = _v2_deployment(tmp_path)
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="not admitted"):
        _v2_admit(module, lock, digest, host_machine="arm64")


def test_v2_admission_rejects_a_missing_podman(tmp_path: Path) -> None:
    """A Linux V2 lock is not admitted when podman is unavailable."""
    lock, digest, _payload = _v2_deployment(tmp_path)
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="not admitted"):
        _v2_admit(module, lock, digest, podman_available=False)


def test_v2_admission_rejects_a_staging_elf_from_a_different_arch(tmp_path: Path) -> None:
    """A Linux V2 lock refuses an AArch64 ELF executable."""
    lock, digest, _payload = _v2_deployment(
        tmp_path,
        executable_bytes=b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0" + b"\0" * 44,
    )
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="not a valid ELF"):
        _v2_admit(module, lock, digest)


def test_v2_admission_rejects_a_malformed_version_output(tmp_path: Path) -> None:
    """A Linux V2 lock refuses a measured version output it cannot parse."""
    lock, digest, _payload = _v2_deployment(tmp_path, version_output="codex-cli 0.153.4x")
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="adapter identity is invalid"):
        _v2_admit(module, lock, digest)


def test_v2_admission_rejects_an_unsupported_target(tmp_path: Path) -> None:
    """A Linux V2 lock refuses an executable target it does not support."""
    lock, _digest, payload = _v2_deployment(tmp_path)
    payload["codex_target"] = "aarch64-unknown-linux-musl"
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="adapter identity is invalid"):
        _v2_admit(module, lock, _sha256(lock))


def test_v2_admission_rejects_a_wrong_guest_image_platform(tmp_path: Path) -> None:
    """A Linux V2 lock refuses an executable platform that is not x86_64-linux."""
    lock, _digest, payload = _v2_deployment(tmp_path)
    payload["guest_image_platform"] = "aarch64-linux"
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="adapter identity is invalid"):
        _v2_admit(module, lock, _sha256(lock))


def test_v2_admission_rejects_a_schema_version_outside_the_accepted_range(tmp_path: Path) -> None:
    """A deployment lock with a wrong schema version is not an accepted lock."""
    lock, _digest, payload = _v2_deployment(tmp_path)
    payload["schema_version"] = 3
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="schema is invalid"):
        _v2_admit(module, lock, _sha256(lock))


def test_v2_admission_rejects_an_unsorted_manifest(tmp_path: Path) -> None:
    """A deployment lock with a non-sorted manifest is not verifiable."""
    lock, _digest, payload = _v2_deployment(tmp_path)
    manifest = list(payload["installed_tree_manifest"])
    manifest.reverse()
    payload["installed_tree_manifest"] = manifest
    payload["installed_tree_sha256"] = hashlib.sha256(_canonical(manifest)).hexdigest()
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="sorted"):
        _v2_admit(module, lock, _sha256(lock))


def test_v2_admission_rejects_a_noncanonical_lock(tmp_path: Path) -> None:
    """A deployment lock that is not canonical JSON is not admitted."""
    lock, _digest, payload = _v2_deployment(tmp_path)
    lock.write_bytes(json.dumps(payload, indent=2).encode())
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="not canonical"):
        _v2_admit(module, lock, _sha256(lock))


def test_v2_release_identity_and_asset_name_match_the_host_executable(tmp_path: Path) -> None:
    """V2 helpers name the host-installed Codex executable, not a release tag."""
    lock, digest, _payload = _v2_deployment(tmp_path)
    module = _module()

    admitted = _v2_admit(module, lock, digest)

    assert module.release_identity(admitted.lock) == "codex-cli 0.172.0"
    assert module.asset_name(admitted.lock) == "codex-x86_64-unknown-linux-musl"


def test_v1_release_identity_and_asset_name_are_unchanged(tmp_path: Path) -> None:
    """V1 helpers keep the release tag and archive asset names."""
    lock, digest, _payload = _deployment(tmp_path)
    module = _module()

    admitted = _admit(module, lock, digest)

    assert module.release_identity(admitted.lock) == "rust-v0.153.4"
    assert module.asset_name(admitted.lock) == "codex-aarch64-unknown-linux-musl.zst"


# ---------------------------------------------------------------------------
# Version-3 deployment lock and the V3 request bridge (#3923 increment 2).
# ---------------------------------------------------------------------------

_V3_RELAY_ENDPOINT = "https://api.openai.com"
_V3_GUEST_IMAGE_REF = "ghcr.io/homericintelligence/achaean-lifeboat"


@dataclass(frozen=True, slots=True)
class _ForeignRecord:
    """One locally defined frozen dataclass the bridge must refuse."""

    value: str = "foreign"


def _v3_deployment(
    tmp_path: Path,
    *,
    version_output: str = "codex-cli 0.172.0",
    executable_bytes: bytes | None = None,
) -> tuple[Path, str, dict[str, Any]]:
    """Build one V3 Linux host-Codex deployment with a staged forwarder."""
    lock, _digest, payload = _v2_deployment(
        tmp_path,
        version_output=version_output,
        executable_bytes=executable_bytes,
    )
    forwarder = lock.parent / "forwarder"
    forwarder.write_bytes(b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0" + b"\0" * 44)
    forwarder.chmod(0o700)
    payload = {
        **payload,
        "schema_version": 3,
        "deployment_lock_version": 3,
        "request_schema_version": 3,
        "guest_image_ref": _V3_GUEST_IMAGE_REF,
        "relay_endpoint": _V3_RELAY_ENDPOINT,
        "relay_max_body_bytes": 1048576,
        "forwarder_path": str(forwarder),
        "forwarder_sha256": _sha256(forwarder),
        "forwarder_executable_size": forwarder.stat().st_size,
    }
    lock.write_bytes(_canonical(payload))
    return lock, _sha256(lock), payload


def _v3_admit(module: Any, lock: Path, digest: str, **overrides: Any) -> Any:
    return _v2_admit(module, lock, digest, **overrides)


def test_production_admission_parses_the_version_3_lock(tmp_path: Path) -> None:
    """Production admission returns the accepted Linux x86_64 V3 lock."""
    lock, digest, _payload = _v3_deployment(tmp_path)
    module = _module()

    admitted = _v3_admit(module, lock, digest)

    assert type(admitted.lock) is module.CodexAdapterDeploymentLockV3
    assert admitted.lock.schema_version == 3
    assert admitted.lock.deployment_lock_version == 3
    assert admitted.lock.request_schema_version == 3
    assert admitted.lock.guest_image_ref == _V3_GUEST_IMAGE_REF
    assert admitted.lock.relay_endpoint == _V3_RELAY_ENDPOINT
    assert admitted.lock.relay_max_body_bytes == 1048576


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "host_platform": "darwin",
            "host_machine": "arm64",
            "virtualization_available": True,
            "podman_available": False,
        },
        {"host_machine": "aarch64"},
        {"podman_available": False},
    ],
    ids=("darwin-host", "non-x86_64-machine", "no-podman"),
)
def test_v3_admission_rejects_an_unsupported_host(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    """A V3 lock is admitted on a linux x86_64 host with podman only."""
    lock, digest, _payload = _v3_deployment(tmp_path)
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError):
        _v3_admit(module, lock, digest, **overrides)


@pytest.mark.parametrize(
    "field",
    [
        "guest_image_ref",
        "relay_endpoint",
        "relay_max_body_bytes",
        "forwarder_path",
        "forwarder_sha256",
        "forwarder_executable_size",
    ],
)
def test_v3_lock_requires_every_new_field(tmp_path: Path, field: str) -> None:
    """The V3 lock has an exact field set, as V2 does."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload.pop(field)
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="schema is invalid"):
        _v3_admit(module, lock, _sha256(lock))


def test_v3_lock_rejects_a_request_schema_version_other_than_3(tmp_path: Path) -> None:
    """A V3 lock binds request schema version 3 exactly."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["request_schema_version"] = 1
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="schema is invalid"):
        _v3_admit(module, lock, _sha256(lock))


@pytest.mark.parametrize(
    "ref",
    ["", "Bad/Ref", "a//b", "a/../b", "../x", "a/", "a" * 257],
    ids=(
        "empty",
        "uppercase",
        "double-slash",
        "parent",
        "leading-parent",
        "trailing-slash",
        "too-long",
    ),
)
def test_v3_lock_rejects_a_non_canonical_guest_image_ref(tmp_path: Path, ref: str) -> None:
    """The V3 guest image reference must match the canonical grammar."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["guest_image_ref"] = ref
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError):
        _v3_admit(module, lock, _sha256(lock))


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://api.openai.com",
        "api.openai.com",
        "https://",
        "https://api.openai.com https://api.openai.com",
        "https://api.openai.com/xhttps://y",
        "https://api.openai.com/v1 ",
        "https://api.openai.com:0",
        "https://api.openai.com:65536",
        "https://api.openai.com:99999",
        "https://PLACEHOLDER.invalid",
        "https://api.openai.com/" + "a" * 300,
        "https://api.openai.com/" + "é" * (256 - len("https://api.openai.com/")),
    ],
    ids=(
        "http",
        "no-scheme",
        "empty-host",
        "two-endpoints",
        "embedded-scheme",
        "trailing-space",
        "port-zero",
        "port-over-65535",
        "port-five-digits",
        "placeholder-host",
        "over-length",
        "multibyte-over-byte-bound",
    ),
)
def test_v3_lock_rejects_a_bad_relay_endpoint(tmp_path: Path, endpoint: str) -> None:
    """The relay endpoint is exactly one https:// URL."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["relay_endpoint"] = endpoint
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError):
        _v3_admit(module, lock, _sha256(lock))


@pytest.mark.parametrize(
    "cap",
    [0, -1, 1048577, True],
    ids=("zero", "negative", "over-1mib", "bool"),
)
def test_v3_lock_rejects_an_out_of_range_relay_body_cap(tmp_path: Path, cap: Any) -> None:
    """The relay body cap is an integer within the relay policy bounds."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["relay_max_body_bytes"] = cap
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError):
        _v3_admit(module, lock, _sha256(lock))


def test_v3_lock_rejects_a_forwarder_digest_mismatch(tmp_path: Path) -> None:
    """The staged host forwarder must match its locked digest."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["forwarder_sha256"] = "0" * 64
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="host forwarder"):
        _v3_admit(module, lock, _sha256(lock))


def test_v3_lock_rejects_a_forwarder_size_mismatch(tmp_path: Path) -> None:
    """The staged host forwarder must match its locked size."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["forwarder_executable_size"] = int(payload["forwarder_executable_size"]) + 1
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="host forwarder"):
        _v3_admit(module, lock, _sha256(lock))


def test_v3_lock_rejects_a_non_executable_forwarder(tmp_path: Path) -> None:
    """The staged host forwarder must carry an executable mode."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    Path(payload["forwarder_path"]).chmod(0o600)
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="host forwarder"):
        _v3_admit(module, lock, _sha256(lock))


def test_v3_admission_rejects_a_staging_elf_from_a_different_arch(tmp_path: Path) -> None:
    """A Linux V3 lock refuses an AArch64 ELF executable."""
    lock, digest, _payload = _v3_deployment(
        tmp_path,
        executable_bytes=b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0" + b"\0" * 44,
    )
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError, match="not a valid ELF"):
        _v3_admit(module, lock, digest)


def test_v3_admission_rejects_a_symlinked_forwarder(tmp_path: Path) -> None:
    """A V3 lock rejects a host forwarder path that is a symbolic link."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    forwarder = Path(payload["forwarder_path"])
    link = forwarder.with_name("forwarder-link")
    link.symlink_to(forwarder)
    payload["forwarder_path"] = str(link)
    lock.write_bytes(_canonical(payload))
    module = _module()

    with pytest.raises(module.CodexAdapterAdmissionError):
        _v3_admit(module, lock, _sha256(lock))


@pytest.mark.parametrize(
    ("endpoint", "cap"),
    [
        pytest.param("https://api.openai.com", 1, id="cap-one"),
        pytest.param("https://api.openai.com/v1/responses", 1048576, id="cap-one-mib"),
        pytest.param("https://api.openai.com:65535/v1", 1024, id="max-port"),
        pytest.param(
            "https://api.openai.com/" + "a" * (256 - len("https://api.openai.com/")),
            1024,
            id="max-length",
        ),
    ],
)
def test_v3_lock_accepts_relay_endpoint_and_cap_boundaries(
    tmp_path: Path,
    endpoint: str,
    cap: int,
) -> None:
    """The relay endpoint and body cap accept their documented bounds."""
    lock, _digest, payload = _v3_deployment(tmp_path)
    payload["relay_endpoint"] = endpoint
    payload["relay_max_body_bytes"] = cap
    lock.write_bytes(_canonical(payload))
    module = _module()

    admitted = _v3_admit(module, lock, _sha256(lock))

    assert admitted.lock.relay_endpoint == endpoint
    assert admitted.lock.relay_max_body_bytes == cap


def test_v3_release_identity_and_asset_name_match_the_host_executable(tmp_path: Path) -> None:
    """V3 helpers name the host-installed Codex executable, like V2."""
    lock, digest, _payload = _v3_deployment(tmp_path)
    module = _module()

    admitted = _v3_admit(module, lock, digest)

    assert module.release_identity(admitted.lock) == "codex-cli 0.172.0"
    assert module.asset_name(admitted.lock) == "codex-x86_64-unknown-linux-musl"


def test_bridge_admits_v3_request_with_nested_codex_records(tmp_path: Path) -> None:
    """The isolated helper receives a V3 request with its nested Codex records."""
    from tests.unit.agents import test_codex_isolation
    from tests.unit.agents.test_agent_isolation import _v3_values

    module = _module()
    codex = importlib.import_module("hephaestus.agents.codex_isolation")
    receipt = test_codex_isolation._git_receipt(tmp_path)
    policy = codex.CodexExecutionPolicyV1(
        schema_version=1,
        read_only_mounts=("/work/tree",),
        read_write_mounts=("/work/profile",),
        protected_overlay_mounts=(),
        provider_relay="forwarder_argv",
        command_network="deny",
        max_output_bytes=4096,
        term_grace_seconds=5.0,
        kill_grace_seconds=5.0,
        pipe_close_grace_seconds=5.0,
        inventory_quiescence_seconds=0.5,
        total_deadline=1234.5,
    )
    request = codex.IsolationRequestV3(
        **_v3_values(
            policy=policy,
            policy_digest=codex.canonical_sha256(policy),
            git_receipt=receipt,
            git_receipt_digest=codex.canonical_sha256(receipt),
            monotonic_deadline=time.monotonic() + 60.0,
        )
    )
    source = (
        "class Adapter:\n"
        "    adapter_distribution = 'example-adapter'\n"
        "    adapter_version = '1.0.0'\n"
        "    installed_tree_sha256 = 'a' * 64\n"
        "    def prepare(self, request):\n"
        "        return (\n"
        "            request.worktree_identity,\n"
        "            request.policy.max_output_bytes,\n"
        "            request.policy.provider_relay,\n"
        "            request.git_receipt.canonical_worktree,\n"
        "            request.relay_socket_host_binding[1],\n"
        "            request.lo_bringup,\n"
        "        )\n"
        "    def invoke(self, prepared, auth_path): return None\n"
        "    def destroy(self, prepared): return None\n"
        "def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    adapter = factory()
    try:
        received = adapter.prepare(request)
    finally:
        factory._close()

    assert received == (
        request.worktree_identity,
        policy.max_output_bytes,
        policy.provider_relay,
        receipt.canonical_worktree,
        request.relay_socket_host_binding[1],
        True,
    )


def test_bridge_rejects_a_foreign_class_named_isolation_request_v3() -> None:
    """A foreign dataclass with the accepted name is not encoded as a V3 request."""
    module = _module()
    foreign = make_dataclass("IsolationRequestV3", [], frozen=True)
    foreign.__module__ = "example_adapter"

    with pytest.raises(
        module.CodexAdapterAdmissionError, match="isolated adapter value is invalid"
    ):
        module._encode_adapter_value(foreign())


def test_bridge_still_rejects_a_foreign_dataclass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign dataclass fails on the host encode and in the isolated helper."""
    module = _module()
    with pytest.raises(
        module.CodexAdapterAdmissionError, match="isolated adapter value is invalid"
    ):
        module._encode_adapter_value(_ForeignRecord())

    source = (
        "class Adapter:\n"
        "    adapter_distribution = 'example-adapter'\n"
        "    adapter_version = '1.0.0'\n"
        "    installed_tree_sha256 = 'a' * 64\n"
        "    def prepare(self, request): return 'prepared'\n"
        "    def invoke(self, prepared, auth_path): return None\n"
        "    def destroy(self, prepared): return None\n"
        "def factory(): return Adapter()\n"
    )
    tree = module._VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    factory = module._default_importer(tree, "example_adapter", "factory")
    adapter = factory()
    original = module._encode_adapter_value

    def forged(value: object) -> dict[str, object]:
        if isinstance(value, _ForeignRecord):
            return {"type": "dataclass", "name": "ForeignRecord", "fields": {}}
        return original(value)

    monkeypatch.setattr(module, "_encode_adapter_value", forged)
    try:
        with pytest.raises(
            module.CodexAdapterAdmissionError, match="isolated adapter operation failed"
        ):
            adapter.prepare(_ForeignRecord())
    finally:
        factory._close()


def test_real_adapter_package_passes_the_closed_importer() -> None:
    """The installed adapter package imports through the default closed broker."""
    module = _module()
    source_root = (
        Path(__file__).resolve().parents[3]
        / "packages"
        / "hephaestus_agent_isolation_adapter"
        / "src"
    )
    files = {
        path.relative_to(source_root).as_posix(): path.read_bytes()
        for path in sorted(source_root.rglob("*.py"))
    }
    tree = module._VerifiedInstalledTree(root=source_root, files=files)

    for module_name, expected_versions in (
        ("agent_isolation_adapter.applehv", (2,)),
        ("agent_isolation_adapter.lifecycle", (1, 3)),
    ):
        factory = module._default_importer(tree, module_name, "factory")
        try:
            adapter = factory()
            assert adapter.adapter_distribution == "hephaestus-agent-isolation-adapter"
            assert adapter.adapter_version == "1.0.0"
            assert adapter.installed_tree_sha256 == "0" * 64
            assert expected_versions == adapter.ACCEPTED_REQUEST_SCHEMA_VERSIONS
        finally:
            factory._close()


@pytest.mark.parametrize(
    ("host_platform", "host_machine", "expected"),
    [
        ("linux", "x86_64", True),
        ("linux", "aarch64", False),
        ("darwin", "arm64", False),
        ("darwin", "x86_64", False),
    ],
)
def test_host_requires_codex_isolation_supported_set(
    host_platform: str, host_machine: str, expected: bool
) -> None:
    """Only linux x86_64 requires the Codex isolation adapter."""
    module = _module()
    assert (
        module.host_requires_codex_isolation(host_platform=host_platform, host_machine=host_machine)
        is expected
    )


def test_host_requires_codex_isolation_defaults_to_runtime_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default reads the runtime platform and machine."""
    module = _module()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    assert module.host_requires_codex_isolation() is True

    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module.platform, "machine", lambda: "arm64")
    assert module.host_requires_codex_isolation() is False
