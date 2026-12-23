"""Check the explicit engine process boundary and Linux cleanup observations."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hephaestus.fleet import podman
from tests.unit.fleet.test_fleet_containment import (
    make_toolchain,
    specification,
    trusted_toolchain_home_fixture,  # noqa: F401 - pytest fixture
)

pytestmark = pytest.mark.precommit


@pytest.fixture
def engine_process(monkeypatch, tmp_path: Path):
    """Replace only Podman with an executable that records exact arguments and environment."""
    monkeypatch.setattr(podman, "_SELINUX_ENFORCE", tmp_path / "enforce", raising=False)
    with tempfile.TemporaryDirectory(prefix="hephaestus-podman-", dir=tmp_path) as directory:
        private = Path(directory).resolve() / "engine"
        private.mkdir(mode=0o700)
        executable = private / "podman"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "root = pathlib.Path(__file__).parent\n"
            "with (root / 'calls.jsonl').open('a') as stream:\n"
            " stream.write(json.dumps({'argv':sys.argv[1:],'env':dict(os.environ)})+'\\n')\n"
            "args=sys.argv[1:]\n"
            "if 'create' in args: print('b'*64)\n"
            "elif 'inspect' in args: print(json.dumps([{'Id':'b'*64}]))\n"
            "elif 'exists' in args: sys.exit(int((root / 'exists-code').read_text()))\n"
            "elif 'start' in args: sys.stdout.write(sys.stdin.readline()); sys.stdout.flush()\n"
        )
        executable.chmod(0o700)
        (private / "exists-code").write_text("0")
        home = private / "home"
        home.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as connection:
            socket_path = private / "engine.sock"
            previous_directory = Path.cwd()
            try:
                os.chdir(private)
                connection.bind(socket_path.name)
            finally:
                os.chdir(previous_directory)
            socket_path.chmod(0o600)
            monkeypatch.setenv("CONTAINER_HOST", "unix:///untrusted.sock")
            monkeypatch.setenv("AGAMEMNON_API_KEY", "synthetic-only")
            monkeypatch.setenv("HTTP_PROXY", "http://synthetic.invalid")
            monkeypatch.setattr(podman, "_execution_profile", lambda: "keep-id-cgroups")
            engine = podman.PodmanEngine(executable, socket_path, home)
            yield engine, private
            engine.close()


def test_engine_fixture_stays_below_pytest_scratch(engine_process, tmp_path: Path) -> None:
    """Keep the engine socket below the verifier-provided pytest scratch path."""
    _, private = engine_process

    assert private.is_relative_to(tmp_path.resolve())


def test_explicit_engine_context_and_finite_container_environment(engine_process, tmp_path):
    """No ambient context, image environment, proxy, or authority can enter a tool container."""
    from hephaestus.fleet.containment import TOOL_ENVIRONMENT

    engine, private = engine_process
    spec = specification(tmp_path)
    assert engine.create(spec, "c" * 32) == "b" * 64
    call = json.loads((private / "calls.jsonl").read_text().splitlines()[0])
    args, environment = call["argv"], call["env"]
    assert args[:3] == ["--remote", "--url", "unix://" + str(private / "engine.sock")]
    assert "--unsetenv-all" in args and "--http-proxy=false" in args
    assert "--pull=never" in args and "--network=slirp4netns" in args
    assert "--userns=keep-id" in args
    assert f"--user={os.getuid()}:{os.getgid()}" in args
    assert "--cap-drop=ALL" in args and "--read-only" in args
    assert "--security-opt=no-new-privileges" in args
    assert "--memory-swap=" + str(spec.memory_bytes) in args
    assert args[-4:] == [spec.image_digest, "exec-server", "--listen", "stdio"]
    actual_env = dict(
        args[index + 1].split("=", 1) for index, arg in enumerate(args) if arg == "--env"
    )
    assert actual_env == TOOL_ENVIRONMENT
    assert actual_env["TOKIO_WORKER_THREADS"] == "2"
    assert set(environment) <= {
        "HOME",
        "PATH",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "GOMAXPROCS",
        "LC_CTYPE",
    }
    assert environment["HOME"] == str((private / "home").resolve())
    assert environment["GOMAXPROCS"] == "2"
    assert "--mount" in args and str(spec.workspace) in args[args.index("--mount") + 1]


def test_toolchain_container_mounts_root_read_only_and_prefixes_path(
    engine_process, tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Expose the trusted host toolchain without changing the finite base environment."""
    from dataclasses import replace

    from hephaestus.fleet.containment import TOOL_ENVIRONMENT

    engine, private = engine_process
    toolchain = make_toolchain(tmp_path / "toolchain")
    spec = replace(specification(tmp_path), toolchain=toolchain)

    assert engine.create(spec, "c" * 32) == "b" * 64
    arguments = json.loads((private / "calls.jsonl").read_text().splitlines()[0])["argv"]
    mounts = [arguments[index + 1] for index, value in enumerate(arguments) if value == "--mount"]
    assert mounts == [
        f"type=bind,src={spec.workspace},dst=/workspace,rw,bind-propagation=rprivate,relabel=private",
        f"type=bind,src={toolchain.root},dst=/opt/toolchain,ro,bind-propagation=rprivate",
    ]
    environment = dict(
        arguments[index + 1].split("=", 1)
        for index, value in enumerate(arguments)
        if value == "--env"
    )
    assert environment == {
        **TOOL_ENVIRONMENT,
        "PATH": f"{toolchain.container_bin}:{TOOL_ENVIRONMENT['PATH']}",
    }


@pytest.mark.parametrize(
    "source,destination",
    [
        ("/trusted/toolchain,ro", "/opt/toolchain"),
        ("/trusted/toolchain\n--privileged", "/opt/toolchain"),
        ("/trusted/toolchain", "/opt/toolchain,rw"),
        ("/trusted/toolchain", "/opt/toolchain\r--privileged"),
    ],
)
def test_bind_mount_rejects_podman_grammar_delimiters(source: str, destination: str) -> None:
    """Validate every mount field before interpolating the Podman argument."""
    with pytest.raises(ValueError, match="unsupported_container_mount"):
        podman._bind_mount(source, destination)


def test_single_id_no_cgroup_profile_is_explicit_and_disables_budget_flags(
    engine_process, tmp_path: Path, monkeypatch
):
    """Support a user-namespace-only engine without claiming cgroup resource enforcement."""
    engine, private = engine_process
    monkeypatch.setattr(podman, "_execution_profile", lambda: "single-id-no-cgroups")

    assert engine.create(specification(tmp_path), "c" * 32) == "b" * 64
    arguments = json.loads((private / "calls.jsonl").read_text().splitlines()[0])["argv"]
    assert "--user=0:0" in arguments
    assert "--userns=keep-id" not in arguments
    assert "--cgroups=disabled" in arguments
    assert not any(
        argument.startswith(("--cpus=", "--memory=", "--pids-limit=")) for argument in arguments
    )
    assert [argument for argument in arguments if argument.startswith("--cap-add=")] == [
        "--cap-add=SYS_ADMIN",
        "--cap-add=SETUID",
        "--cap-add=SETGID",
        "--cap-add=SETFCAP",
    ]
    assert arguments[-2:] == ["--linux-sandbox-pid-namespace", "inherit"]
    assert engine.identity()["executionProfile"] == "single-id-no-cgroups"


def test_root_in_remapped_userns_uses_single_id_profile(monkeypatch) -> None:
    """A root-in-userns engine is rootful Podman, not a keep-id rootless engine."""
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(Path, "read_text", lambda self: "0 1056 1\n")
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    assert podman._subordinate_ids_available() is False
    assert podman._execution_profile() == "single-id-no-cgroups"

    monkeypatch.setattr(Path, "read_text", lambda self: "0 0 4294967295\n")
    assert podman._subordinate_ids_available() is True
    monkeypatch.setattr(os, "access", lambda path, mode: True)
    assert podman._execution_profile() == "keep-id-cgroups"


def _provider_spec(tmp_path: Path):
    """Use a per-agent state directory and selected read-only provider files."""
    from dataclasses import replace

    from hephaestus.fleet.containment import ContainerProvider, ProviderMount

    spec = specification(tmp_path)
    state = tmp_path / "agent-1"
    state.mkdir(mode=0o700)
    installation = tmp_path / "codex-install"
    installation.mkdir()
    executable = installation / "codex"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)
    config = tmp_path / "config.toml"
    config.write_text('model_provider = "comet"\n')
    config.chmod(0o600)
    auth = tmp_path / "auth.json"
    auth.write_text("{}\n")
    auth.chmod(0o600)
    provider = ContainerProvider(
        agent_id="agent-1",
        state=state,
        installation=installation,
        executable="/usr/local/lib/codex/codex",
        mounts=(
            ProviderMount(config, "/home/agent/.codex/config.toml"),
            ProviderMount(auth, "/home/agent/.codex/auth.json"),
        ),
    )
    return replace(spec, provider=provider)


def test_provider_container_uses_read_only_config_and_writable_agent_state(
    engine_process, tmp_path: Path
):
    """Run the host installation in one agent container with outbound networking."""
    from hephaestus.fleet.containment import AGENT_ENVIRONMENT, PROVIDER_APP_SERVER_ARGS

    engine, private = engine_process
    spec = _provider_spec(tmp_path)
    assert engine.create(spec, "c" * 32) == "b" * 64
    arguments = json.loads((private / "calls.jsonl").read_text().splitlines()[0])["argv"]
    assert "--network=slirp4netns" in arguments
    assert "--network=none" not in arguments
    assert f"--user={os.getuid()}:{os.getgid()}" in arguments
    assert "--userns=keep-id" in arguments
    assert "--entrypoint=/usr/local/lib/codex/codex" in arguments
    assert arguments[-len(PROVIDER_APP_SERVER_ARGS) :] == PROVIDER_APP_SERVER_ARGS
    assert "exec-server" not in arguments
    mounts = [arguments[index + 1] for index, value in enumerate(arguments) if value == "--mount"]
    state_mount = next(
        mount
        for mount in mounts
        if f"src={spec.provider.state}" in mount and "dst=/home/agent/.codex," in mount
    )
    assert ",rw," in state_mount and "relabel=private" in state_mount
    installation_mount = next(
        mount
        for mount in mounts
        if f"src={spec.provider.installation}" in mount and "dst=/usr/local/lib/codex" in mount
    )
    assert ",ro," in installation_mount
    config_mount = next(mount for mount in mounts if "dst=/home/agent/.codex/config.toml" in mount)
    credential_mount = next(
        mount for mount in mounts if "dst=/home/agent/.codex/auth.json" in mount
    )
    assert ",ro," in config_mount and ",ro," in credential_mount
    actual_environment = dict(
        arguments[index + 1].split("=", 1)
        for index, value in enumerate(arguments)
        if value == "--env"
    )
    assert actual_environment == AGENT_ENVIRONMENT
    assert "--publish" not in arguments and not any(
        argument.startswith("--publish=") for argument in arguments
    )


def test_toolchain_provider_container_prefixes_agent_path(
    engine_process, tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Keep provider credentials finite while exposing the declared toolchain."""
    from dataclasses import replace

    from hephaestus.fleet.containment import AGENT_ENVIRONMENT

    engine, private = engine_process
    toolchain = make_toolchain(tmp_path / "toolchain")
    spec = replace(_provider_spec(tmp_path), toolchain=toolchain)
    assert engine.create(spec, "c" * 32) == "b" * 64
    arguments = json.loads((private / "calls.jsonl").read_text().splitlines()[0])["argv"]
    environment = dict(
        arguments[index + 1].split("=", 1)
        for index, value in enumerate(arguments)
        if value == "--env"
    )
    assert environment == {
        **AGENT_ENVIRONMENT,
        "PATH": f"{toolchain.container_bin}:{AGENT_ENVIRONMENT['PATH']}",
    }
    assert AGENT_ENVIRONMENT["PATH"] == "/usr/bin:/bin"
    mounts = [arguments[index + 1] for index, value in enumerate(arguments) if value == "--mount"]
    assert (
        f"type=bind,src={toolchain.root},dst=/opt/toolchain,ro,bind-propagation=rprivate" in mounts
    )


def test_engine_attachment_uses_the_owned_full_id_and_real_stdio(engine_process):
    """Preserve exec-server streams without a shell or implicit container selection."""
    engine, private = engine_process
    process = engine.attach("b" * 64)
    output, _ = process.communicate(b"synthetic-no-auth\n", timeout=3)
    assert output == b"synthetic-no-auth\n" and process.returncode == 0
    call = json.loads((private / "calls.jsonl").read_text().splitlines()[0])
    assert call["argv"][-5:] == [
        "start",
        "--attach",
        "--interactive",
        "--sig-proxy=false",
        "b" * 64,
    ]


def test_attachment_close_attempts_each_process_and_retains_failed_ownership(
    engine_process, monkeypatch
):
    """One failed local cleanup must not leave other owned attachments running."""
    engine, _private = engine_process
    first = engine.attach("b" * 64)
    second = engine.attach("b" * 64)
    terminate = first.terminate

    def fail_terminate():
        raise OSError("fixture_termination_uncertain")

    try:
        monkeypatch.setattr(first, "terminate", fail_terminate)
        with pytest.raises((OSError, BaseExceptionGroup)):
            engine.close()
        assert second.poll() is not None
        assert all(stream.closed for stream in (second.stdin, second.stdout, second.stderr))
        assert first in engine.attachments
    finally:
        monkeypatch.setattr(first, "terminate", terminate)
        engine.close()
    assert first.poll() is not None
    assert engine.attachments == []


def test_tool_hostname_and_environment_are_explicit_before_engine_creation(
    engine_process, tmp_path
):
    """Prevent a runtime-generated hostname from extending the finite tool environment."""
    engine, private = engine_process
    engine.create(specification(tmp_path), "c" * 32)
    arguments = json.loads((private / "calls.jsonl").read_text().splitlines()[0])["argv"]
    assert "--hostname=fleet-tool" in arguments
    assert any(
        argument == "--env" and arguments[index + 1] == "HOSTNAME=fleet-tool"
        for index, argument in enumerate(arguments)
    )


def test_workspace_gets_a_private_selinux_label_without_disabling_enforcement(
    engine_process, tmp_path
):
    """Relabel only the exclusive workspace bind for its private container domain."""
    engine, private = engine_process
    engine.create(specification(tmp_path), "c" * 32)
    arguments = json.loads((private / "calls.jsonl").read_text().splitlines()[0])["argv"]
    assert arguments[arguments.index("--mount") + 1].endswith(
        ",bind-propagation=rprivate,relabel=private"
    )
    assert "--security-opt=label=disable" not in arguments
    assert "--privileged" not in arguments


@pytest.mark.parametrize("container_id", ["short-id", "--all", "b" * 63, "../other"])
def test_engine_refuses_ambiguous_container_targets(engine_process, container_id):
    """No lifecycle command can target a name, option, prefix, or unrelated selector."""
    engine, private = engine_process
    with pytest.raises(ValueError, match="invalid_container_identity"):
        engine.remove(container_id)
    assert not (private / "calls.jsonl").exists()


def test_engine_distinguishes_absent_from_unavailable(engine_process):
    """An engine error cannot establish causal container absence."""
    engine, private = engine_process
    assert engine.exists("b" * 64) is True
    (private / "exists-code").write_text("1")
    assert engine.exists("b" * 64) is False
    (private / "exists-code").write_text("125")
    with pytest.raises(RuntimeError, match="engine_command_failed"):
        engine.exists("b" * 64)


def test_engine_stops_a_command_when_output_exceeds_the_capture_limit(tmp_path):
    """Stop an engine command before excess output can consume host memory."""
    executable = tmp_path / "podman"
    sentinel = tmp_path / "continued-after-overflow"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        "os.write(1, b'x' * (1024 * 1024 + 1))\n"
        "time.sleep(3)\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('continued')\n"
    )
    executable.chmod(0o700)
    engine = object.__new__(podman.PodmanEngine)
    engine.executable = executable
    engine.socket_path = tmp_path / "unused.sock"
    engine.environment = {}

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="engine_response_limit"):
        engine.exists("b" * 64)

    assert time.monotonic() - started < 2
    assert not sentinel.exists()


def test_engine_identity_binds_executable_and_socket_replacement(engine_process):
    """Replacement of either control endpoint changes the durable context identity."""
    engine, private = engine_process
    before = engine.identity()
    (private / "podman").write_text("#!/bin/sh\nexit 99\n")
    assert engine.identity() != before


@pytest.mark.parametrize("source", ["home", "engine_parent"])
def test_engine_refuses_workspace_overlap_with_control_authority(engine_process, tmp_path, source):
    """Do not mount the engine socket or its private configuration into contained tools."""
    from dataclasses import replace

    engine, private = engine_process
    workspace = private / "home" if source == "home" else private
    spec = replace(specification(tmp_path), workspace=workspace)
    with pytest.raises(ValueError, match="engine_authority_overlap"):
        engine.create(spec, "c" * 32)
    assert not (private / "calls.jsonl").exists()


@pytest.fixture
def kernel_files(tmp_path, monkeypatch):
    """Supply synthetic Linux proc and cgroup files at the filesystem boundary."""
    proc, cgroup = tmp_path / "proc", tmp_path / "cgroup"
    proc.mkdir()
    cgroup.mkdir()
    monkeypatch.setattr(podman, "_PROC", proc)
    monkeypatch.setattr(podman, "_CGROUP", cgroup)
    monkeypatch.setattr(podman, "_SELINUX_ENFORCE", tmp_path / "enforce", raising=False)
    monkeypatch.setattr(podman.sys, "platform", "linux")
    boot = proc / "sys/kernel/random/boot_id"
    boot.parent.mkdir(parents=True)
    boot.write_text("synthetic-boot-1\n")
    cid = "b" * 64
    scope = cgroup / "user.slice" / f"libpod-{cid}.scope"
    scope.mkdir(parents=True)
    (scope / "cgroup.procs").write_text("123\n456\n")
    (scope / "memory.max").write_text(str(1024**3))
    (scope / "cpu.max").write_text("100000 100000")
    (scope / "pids.max").write_text("128")
    for pid in (123, 456):
        base = proc / str(pid)
        base.mkdir()
        fields = ["S"] + ["0"] * 18 + [str(pid * 10)] + ["0"] * 5
        (base / "stat").write_text(f"{pid} (synthetic name) " + " ".join(fields))
        (base / "cgroup").write_text(f"0::/user.slice/libpod-{cid}.scope\n")
        (base / "status").write_text("NoNewPrivs:\t1\nCapEff:\t0000000000000000\n")
        (base / "ns").mkdir()
        for name in ("pid", "mnt", "net", "ipc"):
            (base / "ns" / name).symlink_to(f"{name}:[100]")
    (proc / "self/ns").mkdir(parents=True)
    for name in ("pid", "mnt", "net", "ipc"):
        (proc / "self/ns" / name).symlink_to(f"{name}:[200]")
    snapshot = {"State": {"Pid": 123, "CgroupPath": f"/user.slice/libpod-{cid}.scope"}}
    return podman.LinuxKernel(), proc, scope, snapshot, specification(tmp_path)


def test_kernel_observation_binds_limits_namespaces_and_original_processes(kernel_files):
    """Capture immutable process identities and recheck their absence after disposal."""
    kernel, proc, scope, snapshot, spec = kernel_files
    before = kernel.capture("b" * 64, snapshot, spec)
    assert before["processes"] == [
        {"pid": 123, "startTimeTicks": "1230"},
        {"pid": 456, "startTimeTicks": "4560"},
    ]
    assert kernel.absent(before) is False
    import shutil

    shutil.rmtree(scope)
    assert kernel.absent(before) is False
    for pid in (123, 456):
        shutil.rmtree(proc / str(pid))
    assert kernel.absent(before) is True
    (proc / "sys/kernel/random/boot_id").write_text("different-boot")
    assert kernel.absent(before) is False


def test_kernel_no_cgroup_observation_uses_pid_namespace(kernel_files):
    """Without delegated cgroups, retain process cleanup proof and disclose missing budgets."""
    kernel, proc, _scope, snapshot, spec = kernel_files
    snapshot["State"]["CgroupPath"] = ""

    before = kernel.capture("b" * 64, snapshot, spec)
    assert before["cgroupPath"] == ""
    assert before["limitsEnforced"] is False
    assert before["processes"] == [
        {"pid": 123, "startTimeTicks": "1230"},
        {"pid": 456, "startTimeTicks": "4560"},
    ]
    assert kernel.absent(before) is False
    import shutil

    for pid in (123, 456):
        shutil.rmtree(proc / str(pid))
    assert kernel.absent(before) is True


def test_kernel_no_cgroup_rejects_unreadable_owned_processes(kernel_files, monkeypatch):
    """An owned process with an ambiguous namespace read must fail observation closed."""
    kernel, proc, _scope, snapshot, spec = kernel_files
    snapshot["State"]["CgroupPath"] = ""
    real_readlink = podman.os.readlink

    def guarded_readlink(path):
        if path == proc / "456/ns/pid":
            raise PermissionError("hidepid-owned")
        return real_readlink(path)

    monkeypatch.setattr(podman.os, "readlink", guarded_readlink)
    with pytest.raises(ValueError, match="kernel_boundary_unconfirmed"):
        kernel.capture("b" * 64, snapshot, spec)


def test_kernel_single_id_requires_exact_nested_sandbox_capabilities(kernel_files):
    """The fallback kernel boundary permits only its four measured capabilities."""
    kernel, proc, _scope, snapshot, spec = kernel_files
    snapshot["State"]["CgroupPath"] = ""
    mask = (1 << 31) | (1 << 21) | (1 << 7) | (1 << 6)
    for pid in (123, 456):
        (proc / str(pid) / "status").write_text(f"NoNewPrivs:\t1\nCapEff:\t{mask:016x}\n")

    before = kernel.capture("b" * 64, snapshot, spec, execution_profile="single-id-no-cgroups")
    assert before["limitsEnforced"] is False
    (proc / "123/status").write_text("NoNewPrivs:\t1\nCapEff:\t0000000000000000\n")
    with pytest.raises(ValueError, match="kernel_boundary_unconfirmed"):
        kernel.capture("b" * 64, snapshot, spec, execution_profile="single-id-no-cgroups")


def test_kernel_no_cgroup_skips_unreadable_unrelated_processes(kernel_files, monkeypatch):
    """Hidepid on unrelated host processes must not hide the container namespace."""
    kernel, proc, _scope, snapshot, spec = kernel_files
    snapshot["State"]["CgroupPath"] = ""
    unreadable = proc / "999/ns"
    unreadable.mkdir(parents=True)
    (unreadable / "pid").symlink_to("pid:[999]")
    real_readlink = podman.os.readlink

    def guarded_readlink(path):
        if path == unreadable / "pid":
            raise PermissionError("hidepid")
        return real_readlink(path)

    real_stat = podman.Path.stat

    def unrelated_owner(path, *args, **kwargs):
        if path == proc / "999":
            return SimpleNamespace(st_uid=podman.os.getuid() + 1)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(podman.os, "readlink", guarded_readlink)
    monkeypatch.setattr(podman.Path, "stat", unrelated_owner)

    before = kernel.capture("b" * 64, snapshot, spec)
    assert [process["pid"] for process in before["processes"]] == [123, 456]


@pytest.mark.parametrize(
    "failure", ["foreign_scope", "memory", "cpu", "pids", "namespace", "capability", "privilege"]
)
def test_kernel_rejects_incomplete_or_different_enforcement(kernel_files, failure):
    """The engine inspect response alone cannot establish the process boundary."""
    kernel, proc, scope, snapshot, spec = kernel_files
    if failure == "foreign_scope":
        snapshot["State"]["CgroupPath"] = "/user.slice/other.scope"
    elif failure in {"memory", "cpu", "pids"}:
        (
            scope / {"memory": "memory.max", "cpu": "cpu.max", "pids": "pids.max"}[failure]
        ).write_text("max")
    elif failure == "namespace":
        target = proc / "123/ns/net"
        target.unlink()
        target.symlink_to("net:[200]")
    else:
        (proc / "123/status").write_text(
            "NoNewPrivs:\t0\nCapEff:\t0\n"
            if failure == "privilege"
            else "NoNewPrivs:\t1\nCapEff:\t1\n"
        )
    with pytest.raises(ValueError, match="kernel_boundary_unconfirmed"):
        kernel.capture("b" * 64, snapshot, spec)


def test_capture_process_skips_zombie_non_primary_process(monkeypatch, tmp_path: Path) -> None:
    """A short-lived child that became a zombie cannot hold capabilities or escape."""
    proc = tmp_path / "proc"
    proc.mkdir()
    kernel = podman.LinuxKernel()
    monkeypatch.setattr(podman, "_PROC", proc)
    status = tmp_path / "status"
    status.write_text("Name:\tgit\nState:\tZ (zombie)\nCapEff:\t0000000000000000\n")
    monkeypatch.setattr(
        podman, "_read", lambda path: status.read_text() if path.name == "status" else ""
    )
    assert kernel._capture_process(123, None, None, "single-id-no-cgroups", primary=False) is None
