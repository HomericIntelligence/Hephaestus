"""Check owned container lifecycle at the engine and kernel observation boundaries."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.precommit


def specification(tmp_path):
    """Use one admitted workspace and an immutable synthetic image identity."""
    from hephaestus.fleet.containment import ContainerSpec

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return ContainerSpec(
        worker_id="worker-1",
        session_id="session-1",
        execution_id="execution-1",
        generation=1,
        workspace=workspace,
        image_digest="sha256:" + "a" * 64,
        cpus=1,
        memory_bytes=1024**3,
        pids_limit=128,
    )


def test_process_cleanup_oserror_retains_uncertain_lease(tmp_path: Path) -> None:
    """A runner cleanup failure cannot supply a confirmed container disposal."""
    owner = supervisor(tmp_path)
    cause = TimeoutError("fixed child exit was not confirmed")
    failure = OSError("process cleanup could not be confirmed")
    failure.__cause__ = cause
    try:
        lease = owner.create(specification(tmp_path))
        owner.start(lease["leaseId"])
        owner.engine.remove = Mock(side_effect=failure)
        result = owner.dispose(lease["leaseId"])
        assert result["phase"] == "uncertain"
        assert result["waitingReason"] == "container_disposal_unconfirmed"
        assert "disposal" not in result
        assert owner.inspect(lease["leaseId"])["phase"] == "uncertain"
        assert owner.engine.present
        assert failure.__cause__ is cause
        owner.engine.remove.assert_called_once_with(lease["containerId"])
    finally:
        owner.close()


class Engine:
    """Substitute only the external container engine and preserve its call order."""

    def __init__(self, profile="keep-id-cgroups") -> None:
        self.calls: list[str] = []
        self.snapshot = None
        self.present = False
        self.fail_remove = False
        self.profile = profile
        self.mutate = lambda snapshot: None

    def identity(self):
        return {
            "socket": "/run/user/1000/podman/podman.sock",
            "ownerUid": 1000,
            "executionProfile": self.profile,
        }

    def create(self, spec, lease_id):
        self.calls.append("create")
        self.present = True
        self.snapshot = {
            "Id": "b" * 64,
            "Image": spec.image_digest,
            "Config": {
                "User": f"{os.getuid()}:{os.getgid()}",
                "Hostname": "fleet-tool",
                "Entrypoint": ["/opt/codex-bin/codex"],
                "Cmd": ["exec-server", "--listen", "stdio"],
                "Labels": {"hi.fleet.lease": lease_id},
                "Env": [
                    "HOME=/workspace/.fleet-runtime/home",
                    "XDG_CONFIG_HOME=/workspace/.fleet-runtime/xdg/config",
                    "XDG_CACHE_HOME=/workspace/.fleet-runtime/xdg/cache",
                    "XDG_DATA_HOME=/workspace/.fleet-runtime/xdg/data",
                    "TMPDIR=/tmp",
                    "TMP=/tmp",
                    "TEMP=/tmp",
                    "PATH=/usr/bin:/bin",
                    "SHELL=/bin/sh",
                    "LANG=C.UTF-8",
                    "TOKIO_WORKER_THREADS=2",
                    "HOSTNAME=fleet-tool",
                ],
            },
            "HostConfig": {
                "ReadonlyRootfs": True,
                "Privileged": False,
                "NetworkMode": "slirp4netns",
                "PidMode": "private",
                "IpcMode": "private",
                "UsernsMode": "keep-id",
                "CgroupMode": "private",
                "Tmpfs": {"/tmp": "rw,nosuid,nodev,noexec,size=64m,mode=1777"},
                "SecurityOpt": ["no-new-privileges"],
                "CapAdd": [],
                "CapDrop": ["ALL"],
                "RestartPolicy": {"Name": "no"},
                "Memory": spec.memory_bytes,
                "MemorySwap": spec.memory_bytes,
                "NanoCpus": spec.cpus * 10**9,
                "PidsLimit": spec.pids_limit,
                "Devices": [],
                "PortBindings": {},
            },
            "EffectiveCaps": [],
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(spec.workspace),
                    "Destination": "/workspace",
                    "RW": True,
                }
            ],
            "State": {
                "Running": False,
                "Pid": 0,
                "Status": "created",
                "StartedAt": "0001-01-01T00:00:00Z",
            },
        }
        if self.profile == "single-id-no-cgroups":
            self.snapshot["Config"]["User"] = "0:0"
            self.snapshot["Config"]["Cmd"] = [
                "exec-server",
                "--listen",
                "stdio",
                "--linux-sandbox-pid-namespace",
                "inherit",
            ]
            self.snapshot["HostConfig"].update(
                UsernsMode="",
                Memory=0,
                MemorySwap=0,
                NanoCpus=0,
                PidsLimit=0,
                CapAdd=["SYS_ADMIN", "SETUID", "SETGID", "SETFCAP"],
            )
            self.snapshot["EffectiveCaps"] = [
                "CAP_SYS_ADMIN",
                "CAP_SETUID",
                "CAP_SETGID",
                "CAP_SETFCAP",
            ]
        self.mutate(self.snapshot)
        return self.snapshot["Id"]

    def inspect(self, container_id):
        self.calls.append("inspect")
        assert container_id == "b" * 64
        return copy.deepcopy(self.snapshot)

    def attach(self, container_id):
        self.calls.append("attach")
        assert self.present and container_id == self.snapshot["Id"]
        self.snapshot["State"].update(Running=True, Pid=123)
        return object()

    def remove(self, container_id):
        self.calls.append("remove")
        assert container_id == "b" * 64
        if self.fail_remove:
            raise OSError("synthetic engine unavailable")
        self.present = False

    def exists(self, container_id):
        self.calls.append("exists")
        assert container_id == "b" * 64
        return self.present


class Kernel:
    """Supply actual-boundary observation outcomes without pretending to run a container."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.empty = True
        self.fail_capture = False
        self.boot = "boot-1"

    def capture(self, container_id, snapshot, spec, execution_profile="keep-id-cgroups"):
        self.engine.calls.append("capture")
        if self.fail_capture:
            raise OSError("synthetic kernel unavailable")
        return {
            "bootId": self.boot,
            "containerId": container_id,
            "cgroupPath": f"/sys/fs/cgroup/libpod-{container_id}.scope",
            "processes": [{"pid": 123, "startTimeTicks": "456"}],
        }

    def absent(self, observation):
        self.engine.calls.append("observe_absent")
        return self.empty and observation["bootId"] == self.boot


def supervisor(tmp_path, engine=None, kernel=None):
    """Construct the real journal owner with deterministic external boundaries."""
    from hephaestus.fleet.containment import ContainedExecSupervisor

    engine = engine or Engine()
    return ContainedExecSupervisor(tmp_path / "state", engine, kernel or Kernel(engine))


def test_execution_observation_preserves_lifecycle_and_journal(tmp_path):
    """Observe stopped and active boundaries without another lifecycle effect."""
    owner = supervisor(tmp_path)
    try:
        created = owner.create(specification(tmp_path))
        before = list(owner.journal.records)
        assert owner.observe_execution(created["leaseId"], active=False) == created
        assert owner.journal.records == before
        assert "attach" not in owner.engine.calls
        owner.start(created["leaseId"])
        active = owner.inspect(created["leaseId"])
        before = list(owner.journal.records)
        assert owner.observe_execution(created["leaseId"], active=True) == active
        assert owner.journal.records == before
        assert owner.engine.calls.count("create") == owner.engine.calls.count("attach") == 1
        assert "remove" not in owner.engine.calls
    finally:
        owner.close()


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("unknown-lease", "container_observation_unavailable"),
        ("engine", "engine_context_changed"),
        ("policy", "container_policy_mismatch"),
        ("kernel", "container_observation_unavailable"),
        ("boot", "kernel_observation_changed"),
        ("missing-runtime", "kernel_observation_changed"),
        ("stopped", "container_running_state_changed"),
        ("uncertain", "container_phase_not_ready"),
        ("disposed", "container_phase_not_ready"),
        ("protected-workspace", "supervisor_storage_overlap"),
    ],
)
def test_execution_observation_rejects_changed_boundary(tmp_path, monkeypatch, failure, expected):
    """Reject unavailable or changed evidence without a lifecycle retry."""
    owner = supervisor(tmp_path)
    try:
        lease = owner.create(specification(tmp_path))
        lease_id = lease["leaseId"]
        owner.start(lease_id)
        if failure == "unknown-lease":
            lease_id = "absent"
        elif failure == "engine":
            monkeypatch.setattr(owner.engine, "identity", lambda: {"socket": "other"})
        elif failure == "policy":
            owner.engine.snapshot["HostConfig"]["NetworkMode"] = "host"
        elif failure == "kernel":
            owner.kernel.fail_capture = True
        elif failure == "boot":
            owner.kernel.boot = "boot-2"
        elif failure == "missing-runtime":
            owner.leases[lease_id].pop("runtime")
        elif failure == "stopped":
            owner.engine.snapshot["State"]["Running"] = False
        elif failure in {"uncertain", "disposed"}:
            owner.leases[lease_id]["phase"] = failure
        elif failure == "protected-workspace":
            owner.protected_roots = (specification(tmp_path).workspace,)
        before = list(owner.journal.records)
        with pytest.raises(ValueError, match=expected):
            owner.observe_execution(lease_id, active=True)
        assert owner.journal.records == before
        assert owner.engine.calls.count("create") == owner.engine.calls.count("attach") == 1
        assert "remove" not in owner.engine.calls
    finally:
        owner.close()


def test_disposal_requires_causal_kernel_absence_and_retains_a_durable_receipt(tmp_path):
    """Never treat an engine remove acknowledgment or process-stream exit as disposal."""
    owner = supervisor(tmp_path)
    spec = specification(tmp_path)
    try:
        lease = owner.create(spec)
        owner.start(lease["leaseId"])
        receipt = owner.dispose(lease["leaseId"])
        assert receipt["phase"] == "disposed"
        assert receipt["disposal"]["confirmed"] is True
        assert receipt["disposal"]["containerId"] == "b" * 64
        assert receipt["spec"]["executionId"] == "execution-1"
        assert owner.engine.calls[-4:] == ["capture", "remove", "exists", "observe_absent"]
        before = receipt["disposal"]["before"]
        assert before["processes"] == [{"pid": 123, "startTimeTicks": "456"}]
    finally:
        owner.close()
    reopened = supervisor(tmp_path)
    try:
        assert reopened.inspect(lease["leaseId"])["disposal"] == receipt["disposal"]
        assert reopened.reconcile(lease["leaseId"])["phase"] == "disposed"
        assert reopened.engine.calls == []
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "failure", ["kernel_present", "kernel_unavailable", "engine_unavailable", "boot_changed"]
)
def test_uncertain_disposal_retains_lease_and_does_not_claim_empty(tmp_path, failure):
    """Keep ownership when either control or independent observation is incomplete."""
    owner = supervisor(tmp_path)
    try:
        lease = owner.create(specification(tmp_path))
        owner.start(lease["leaseId"])
        if failure == "kernel_present":
            owner.kernel.empty = False
        elif failure == "kernel_unavailable":
            owner.kernel.fail_capture = True
        elif failure == "engine_unavailable":
            owner.engine.fail_remove = True
        else:
            original = owner.engine.remove

            def remove_and_change_boot(container_id):
                original(container_id)
                owner.kernel.boot = "boot-2"

            owner.engine.remove = remove_and_change_boot
        result = owner.dispose(lease["leaseId"])
        assert result["phase"] == "uncertain"
        assert result.get("disposal", {}).get("confirmed") is not True
        assert owner.inspect(lease["leaseId"])["containerId"] == "b" * 64
        assert "synthetic" not in json.dumps(result)
    finally:
        owner.close()


def test_single_id_no_cgroup_profile_accepts_only_its_explicit_boundary(tmp_path):
    """Accept root mapped to the launcher and zero cgroup budgets only in fallback mode."""
    owner = supervisor(tmp_path, Engine("single-id-no-cgroups"))
    try:
        lease = owner.create(specification(tmp_path))
        assert lease["phase"] == "created"
        owner.engine.snapshot["HostConfig"]["Memory"] = 1024
        with pytest.raises(ValueError, match="container_policy_mismatch"):
            owner.start(lease["leaseId"])
    finally:
        owner.close()


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("HostConfig", "Privileged", True),
        ("HostConfig", "ReadonlyRootfs", False),
        ("HostConfig", "NetworkMode", "host"),
        ("HostConfig", "PidMode", "host"),
        ("HostConfig", "SecurityOpt", []),
        ("HostConfig", "Memory", 2 * 1024**3),
        ("HostConfig", "NanoCpus", 2 * 10**9),
        ("HostConfig", "PidsLimit", 0),
        ("Config", "User", "0"),
        ("Config", "Cmd", ["/bin/sh"]),
        ("Config", "Env", ["CODEX_HOME=/authority"]),
    ],
)
def test_created_boundary_mismatch_never_starts_a_process(tmp_path, section, key, value):
    """Inspect effective image, resource, and authority scope before attachment."""
    engine = Engine()
    engine.mutate = lambda snapshot: snapshot[section].update({key: value})
    owner = supervisor(tmp_path, engine)
    try:
        with pytest.raises(ValueError, match="container_policy_mismatch"):
            owner.create(specification(tmp_path))
        assert "attach" not in engine.calls
        assert "remove" not in engine.calls
        assert owner.inventory()[0]["phase"] == "uncertain"
    finally:
        owner.close()


def test_cross_owner_inspection_cannot_authorize_container_removal(tmp_path):
    """The full container ID and immutable lease label must both match."""
    owner = supervisor(tmp_path)
    try:
        lease = owner.create(specification(tmp_path))
        owner.engine.snapshot["Config"]["Labels"]["hi.fleet.lease"] = "other-owner"
        result = owner.dispose(lease["leaseId"])
        assert result["phase"] == "uncertain"
        assert "remove" not in owner.engine.calls
    finally:
        owner.close()


def test_restart_reconciles_an_uncertain_remove_without_repeating_it(tmp_path):
    """Use retained causal inventory to confirm a lost disposal response after restart."""
    owner = supervisor(tmp_path)
    engine, kernel = owner.engine, owner.kernel
    try:
        lease = owner.create(specification(tmp_path))
        owner.start(lease["leaseId"])
        kernel.empty = False
        assert owner.dispose(lease["leaseId"])["phase"] == "uncertain"
    finally:
        owner.close()
    engine.calls.clear()
    kernel.empty = True
    reopened = supervisor(tmp_path, engine, kernel)
    try:
        result = reopened.reconcile(lease["leaseId"])
        assert result["phase"] == "disposed"
        assert engine.calls == ["exists", "observe_absent"]
    finally:
        reopened.close()


def test_supervisor_metadata_cannot_open_worker_linux_admission(tmp_path):
    """Lifecycle evidence alone does not establish normal remote model-tool routing."""
    from hephaestus.fleet.isolation import require_execution_platform

    owner = supervisor(tmp_path)
    try:
        owner.create(specification(tmp_path))
        with pytest.raises(ValueError, match="linux_execution_requires_verified_boundary"):
            require_execution_platform("linux")
    finally:
        owner.close()


def test_workspace_cannot_overlap_supervisor_authority(tmp_path):
    """Reject a writable source mount containing the private lease journal."""
    from dataclasses import replace

    owner = supervisor(tmp_path)
    try:
        spec = replace(specification(tmp_path), workspace=tmp_path)
        with pytest.raises(ValueError, match="supervisor_storage_overlap"):
            owner.create(spec)
        assert owner.engine.calls == []
    finally:
        owner.close()


@pytest.mark.parametrize(
    "entry",
    [
        "AGAMEMNON_API_KEY=synthetic-test-only",
        "NATS_CLIENT_TOKEN=synthetic-test-only",
        "LD_PRELOAD=/outside/library.so",
        "HOME=/outside",
        "PATH=/usr/bin:/bin",
        "MALFORMED_ENTRY",
    ],
)
def test_effective_tool_environment_must_be_exact_and_unambiguous(tmp_path, entry):
    """Reject inherited authority, duplicate keys, malformed entries, and changed roots."""
    engine = Engine()
    engine.mutate = lambda snapshot: snapshot["Config"]["Env"].append(entry)
    owner = supervisor(tmp_path, engine)
    try:
        with pytest.raises(ValueError, match="container_policy_mismatch"):
            owner.create(specification(tmp_path))
        assert "attach" not in engine.calls
    finally:
        owner.close()


@pytest.mark.parametrize("observation", [None, {"containerId": "d" * 64}])
def test_invalid_kernel_capture_cannot_authorize_start_or_disposal(tmp_path, observation):
    """An incomplete causal observation must retain ownership and prevent removal."""
    owner = supervisor(tmp_path)
    try:
        lease = owner.create(specification(tmp_path))
        owner.kernel.capture = lambda *args: observation
        with pytest.raises(ValueError, match="kernel_observation_invalid"):
            owner.start(lease["leaseId"])
        assert owner.inspect(lease["leaseId"])["phase"] == "uncertain"
        assert owner.dispose(lease["leaseId"])["phase"] == "uncertain"
        assert "remove" not in owner.engine.calls
    finally:
        owner.close()


@pytest.mark.parametrize("exists,absent", [(None, True), (False, None), (False, "unknown")])
def test_disposal_requires_explicit_boolean_absence(tmp_path, exists, absent):
    """A missing or untyped external observation cannot release a retained lease."""
    owner = supervisor(tmp_path)
    try:
        lease = owner.create(specification(tmp_path))
        owner.start(lease["leaseId"])
        owner.engine.exists = lambda *args: exists
        owner.kernel.absent = lambda *args: absent
        assert owner.dispose(lease["leaseId"])["phase"] == "uncertain"
    finally:
        owner.close()


def test_disposal_preserves_original_process_identities(tmp_path):
    """A later inventory cannot erase a process whose absence still needs confirmation."""
    owner = supervisor(tmp_path)
    try:
        lease = owner.create(specification(tmp_path))
        owner.start(lease["leaseId"])
        capture = owner.kernel.capture

        def current_inventory(*args):
            result = capture(*args)
            result["processes"] = [{"pid": 789, "startTimeTicks": "1000"}]
            return result

        owner.kernel.capture = current_inventory
        result = owner.dispose(lease["leaseId"])
        assert result["disposal"]["before"]["processes"] == [
            {"pid": 123, "startTimeTicks": "456"},
            {"pid": 789, "startTimeTicks": "1000"},
        ]
    finally:
        owner.close()


def toolchain_files(root: Path, directory_name: str = "bin") -> None:
    """Create a trusted interpreter and uv pair below one declared root."""
    directory = root / directory_name
    directory.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    for name in ("python3.13", "uv"):
        executable = directory / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o700)


@pytest.fixture(name="trusted_toolchain_home")
def trusted_toolchain_home_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep temporary toolchains outside the simulated host home."""
    home = tmp_path / "host-home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def make_toolchain(root: Path):
    """Construct the declared toolchain after creating its executable files."""
    from hephaestus.fleet.containment import ContainerToolchain

    toolchain_files(root)
    return ContainerToolchain(root=root, interpreter=Path("bin/python3.13"))


def add_toolchain_snapshot(snapshot: dict, spec) -> None:
    """Give an engine snapshot the declared read-only mount and container PATH."""
    snapshot["Mounts"].append(
        {
            "Type": "bind",
            "Source": str(spec.toolchain.root),
            "Destination": "/opt/toolchain",
            "RW": False,
        }
    )
    snapshot["Config"]["Env"] = [
        entry if not entry.startswith("PATH=") else "PATH=/opt/toolchain/bin:/usr/bin:/bin"
        for entry in snapshot["Config"]["Env"]
    ]


def test_toolchain_spec_round_trips_and_inspection_accepts_exact_mount(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Retain and inspect only the declared read-only toolchain and finite PATH."""
    from dataclasses import replace

    from hephaestus.fleet.containment import TOOL_ENVIRONMENT, ContainerSpec

    toolchain = make_toolchain(tmp_path / "toolchain")
    spec = replace(specification(tmp_path), toolchain=toolchain)
    document = json.loads(json.dumps(spec.document()))
    assert document["toolchain"] == {
        "root": str(toolchain.root),
        "interpreter": str(toolchain.interpreter),
    }
    retained = ContainerSpec.from_document(document)
    assert retained.toolchain == toolchain
    assert toolchain.container_bin == "/opt/toolchain/bin"

    engine = Engine()
    engine.mutate = lambda snapshot: add_toolchain_snapshot(snapshot, spec)
    owner = supervisor(tmp_path, engine)
    try:
        lease = owner.create(spec)
        assert lease["spec"]["toolchain"] == document["toolchain"]
        assert TOOL_ENVIRONMENT["PATH"] == "/usr/bin:/bin"
    finally:
        owner.close()


@pytest.mark.parametrize("shape", ["missing", "extra", "writable", "environment", "shadow"])
def test_toolchain_inspection_rejects_undeclared_or_mutable_mounts(
    tmp_path: Path, trusted_toolchain_home: Path, shape: str
) -> None:
    """Reject a missing, additional, writable, or wrongly exposed toolchain."""
    from dataclasses import replace

    spec = replace(specification(tmp_path), toolchain=make_toolchain(tmp_path / "toolchain"))
    engine = Engine()

    def mutate(snapshot: dict) -> None:
        if shape != "missing":
            add_toolchain_snapshot(snapshot, spec)
        if shape == "extra":
            snapshot["Mounts"].append(
                {"Type": "bind", "Source": "/bin", "Destination": "/extra", "RW": False}
            )
        elif shape == "writable":
            snapshot["Mounts"][-1]["RW"] = True
        elif shape == "environment":
            snapshot["Config"]["Env"] = [
                entry if not entry.startswith("PATH=") else "PATH=/usr/bin:/bin"
                for entry in snapshot["Config"]["Env"]
            ]
        elif shape == "shadow":
            snapshot["Mounts"].append(
                {
                    "Type": "bind",
                    "Source": str(spec.toolchain.root / "bin" / "uv"),
                    "Destination": "/opt/toolchain/bin/uv",
                    "RW": False,
                }
            )

    engine.mutate = mutate
    owner = supervisor(tmp_path, engine)
    try:
        with pytest.raises(ValueError, match="container_policy_mismatch"):
            owner.create(spec)
    finally:
        owner.close()


@pytest.mark.parametrize(
    "case,error",
    [
        ("root-writable", "invalid_toolchain_root"),
        ("interpreter-missing", "invalid_toolchain_interpreter"),
        ("interpreter-not-executable", "invalid_toolchain_interpreter"),
        ("interpreter-writable", "invalid_toolchain_interpreter"),
        ("interpreter-outside", "invalid_toolchain_interpreter"),
        ("uv-missing", "invalid_toolchain_uv"),
        ("uv-not-executable", "invalid_toolchain_uv"),
        ("uv-writable", "invalid_toolchain_uv"),
    ],
)
def test_toolchain_rejects_untrusted_executables(
    tmp_path: Path, trusted_toolchain_home: Path, case: str, error: str
) -> None:
    """Require an owned, non-writable interpreter and adjacent uv inside the root."""
    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / "toolchain"
    toolchain_files(root)
    interpreter = Path("bin/python3.13")
    if case == "root-writable":
        root.chmod(0o775)
    elif case == "interpreter-missing":
        (root / interpreter).unlink()
    elif case == "interpreter-not-executable":
        (root / interpreter).chmod(0o600)
    elif case == "interpreter-writable":
        (root / interpreter).chmod(0o720)
    elif case == "interpreter-outside":
        outside = tmp_path / "python3.13"
        outside.write_text("#!/bin/sh\nexit 0\n")
        outside.chmod(0o700)
        assert outside.is_file()
        assert outside.stat().st_mode & 0o111
        assert not outside.resolve().is_relative_to(root.resolve())
        interpreter = Path("../python3.13")
    elif case == "uv-missing":
        (root / "bin/uv").unlink()
    elif case == "uv-not-executable":
        (root / "bin/uv").chmod(0o600)
    elif case == "uv-writable":
        (root / "bin/uv").chmod(0o720)
    with pytest.raises(ValueError, match=error):
        ContainerToolchain(root=root, interpreter=interpreter)


@pytest.mark.parametrize("delimiter", [":", ",", "\n", "\r"])
def test_toolchain_rejects_mount_and_path_grammar_delimiters(
    tmp_path: Path, trusted_toolchain_home: Path, delimiter: str
) -> None:
    """Do not turn declared paths into Podman fields or additional PATH entries."""
    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / f"toolchain{delimiter}suffix"
    toolchain_files(root)
    with pytest.raises(ValueError, match="invalid_toolchain_root"):
        ContainerToolchain(root=root, interpreter=Path("bin/python3.13"))

    root = tmp_path / "toolchain"
    directory_name = f"bin{delimiter}workspace"
    toolchain_files(root, directory_name)
    with pytest.raises(ValueError, match="invalid_toolchain_interpreter"):
        ContainerToolchain(
            root=root,
            interpreter=Path(directory_name) / "python3.13",
        )


def test_retained_toolchain_cannot_add_an_agent_writable_path_entry(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Reject an interpreter bin directory that would append /workspace to PATH."""
    from hephaestus.fleet.containment import TOOL_ENVIRONMENT, container_environment

    root = tmp_path / "toolchain"
    toolchain_files(root, "bin:/workspace")
    document = {
        "root": str(root),
        "interpreter": str(root / "bin:/workspace/python3.13"),
    }
    with pytest.raises(ValueError, match="invalid_toolchain_interpreter"):
        container_environment(TOOL_ENVIRONMENT, document)


def test_retained_toolchain_rejects_parent_components_in_environment_and_inspection(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Reject retained traversal before PATH mapping and retained-spec inspection."""
    from hephaestus.fleet.containment import TOOL_ENVIRONMENT, ContainerSpec, container_environment

    root = tmp_path / "toolchain"
    toolchain_files(root)
    outside = specification(tmp_path).workspace / "python3.13"
    outside.write_text("#!/bin/sh\nexit 0\n")
    outside.chmod(0o700)
    document = {
        "root": str(root),
        "interpreter": str(root / "bin/../../workspace/python3.13"),
    }
    with pytest.raises(ValueError, match="invalid_toolchain_interpreter"):
        container_environment(TOOL_ENVIRONMENT, document)

    retained = specification(tmp_path).document()
    retained["toolchain"] = document
    with pytest.raises(ValueError, match="invalid_toolchain_interpreter"):
        ContainerSpec.from_document(retained)


@pytest.mark.parametrize("name", [".cache", "sessions", "history", "confidential"])
def test_toolchain_rejects_private_descendant_paths(
    tmp_path: Path, trusted_toolchain_home: Path, name: str
) -> None:
    """Do not disclose agent cache, session, history, or confidential descendants."""
    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / "toolchain"
    toolchain_files(root)
    private = root / name / "state.json"
    private.parent.mkdir()
    private.write_text("{}")
    with pytest.raises(ValueError, match="invalid_toolchain_root"):
        ContainerToolchain(root=root, interpreter=Path("bin/python3.13"))


@pytest.mark.parametrize("relative", ["cache/uv", ".codex/auth.json", "credentials.json"])
def test_toolchain_rejects_undeclared_descendant_payloads(
    tmp_path: Path, trusted_toolchain_home: Path, relative: str
) -> None:
    """Expose no payload beyond the declared interpreter, uv, and their parent directories."""
    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / "toolchain"
    toolchain_files(root)
    descendant = root / relative
    descendant.parent.mkdir(parents=True, exist_ok=True)
    descendant.write_text("synthetic credential or cached executable\n")
    with pytest.raises(ValueError, match="invalid_toolchain_root"):
        ContainerToolchain(root=root, interpreter=Path("bin/python3.13"))


def test_toolchain_rejects_a_descendant_that_resolves_outside_the_root(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Reject a toolchain link that can expose an agent-writable external path."""
    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / "toolchain"
    toolchain_files(root)
    outside = tmp_path / "workspace"
    outside.mkdir()
    (root / "bin" / "agent-state").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="invalid_toolchain_root"):
        ContainerToolchain(root=root, interpreter=Path("bin/python3.13"))


@pytest.mark.parametrize("location", ["root", "interpreter"])
def test_toolchain_history_paths_use_toolchain_error_codes(
    tmp_path: Path, trusted_toolchain_home: Path, location: str
) -> None:
    """Classify history-bearing declarations by the rejected toolchain component."""
    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / ("sessions" if location == "root" else "toolchain")
    toolchain_files(root)
    interpreter = Path("bin/python3.13")
    if location == "interpreter":
        (root / "bin").rename(root / "sessions")
        interpreter = Path("sessions/python3.13")
    error = f"invalid_toolchain_{location}"
    with pytest.raises(ValueError, match=error):
        ContainerToolchain(root=root, interpreter=interpreter)


@pytest.mark.parametrize("overlap", ["equal", "inside", "outside"])
def test_toolchain_rejects_every_home_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlap: str
) -> None:
    """Expose neither the host home nor a parent that contains it."""
    from hephaestus.fleet.containment import ContainerToolchain

    home = tmp_path / "home"
    root = home if overlap == "equal" else home / "toolchain"
    if overlap == "outside":
        root = tmp_path / "toolchain"
        home = root / "home"
    toolchain_files(root)
    home.mkdir(exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    with pytest.raises(ValueError, match="invalid_toolchain_root"):
        ContainerToolchain(root=root, interpreter=Path("bin/python3.13"))


def test_toolchain_rejects_a_symlink_root_and_workspace_overlap(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Do not redirect the root or overlap its read-only mount with the workspace."""
    from dataclasses import replace

    from hephaestus.fleet.containment import ContainerToolchain

    root = tmp_path / "toolchain"
    toolchain_files(root)
    link = tmp_path / "toolchain-link"
    link.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="invalid_toolchain_root"):
        ContainerToolchain(root=link, interpreter=Path("bin/python3.13"))
    with pytest.raises(ValueError, match="toolchain_workspace_overlap"):
        replace(specification(tmp_path), toolchain=make_toolchain(tmp_path / "workspace"))

    other = tmp_path / "other"
    other.mkdir()
    spec = specification(other)
    with pytest.raises(ValueError, match="toolchain_workspace_overlap"):
        replace(spec, toolchain=make_toolchain(other / "workspace/toolchain"))

    parent = tmp_path / "parent"
    toolchain = make_toolchain(parent)
    parent_spec = replace(specification(tmp_path), workspace=parent / "bin")
    with pytest.raises(ValueError, match="toolchain_workspace_overlap"):
        replace(parent_spec, toolchain=toolchain)
