"""Single-host multi-process stage isolation and crash recovery (#3915).

Launch several independent ``FleetWorker`` processes on one host, each with its
own state directory, workspace root, Codex home, generation, and capacity, then
drive ``run-stage`` across them over the private Unix sockets. The point is that
a single-host multi-process fleet behaves like independent workers: no shared
journal, socket, or publish state; per-worker generation fencing; and a worker
that dies mid-stage reconciles from its journal without re-executing the stage
or publishing a duplicate pull request.
"""

from __future__ import annotations

import json
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from hephaestus.fleet import worker_cli
from hephaestus.utils.subprocess_registry import process_running
from tests.fixtures.fleet_environment import git_environment

pytestmark = pytest.mark.precommit

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
HARNESS = FIXTURES / "stage_worker_server.py"
PROVIDER = FIXTURES / "fleet_provider.py"
PROMPT = "Implement the admitted stage without publishing this private prompt."
TEST_COMMAND = [
    sys.executable,
    "-c",
    "from pathlib import Path; Path('stage-output.txt').write_text('passed')",
]
WORKSPACE_SCHEMA = "hi/fleet/stage/workspace/v1"


def _git(cwd: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *arguments],
        text=True,
        timeout=30,
        env=git_environment(),
    ).strip()


def _setup_source(root: Path) -> str:
    """Create one isolated git repository and return its base revision."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Stage Test")
    _git(root, "config", "user.email", "stage@example.invalid")
    _git(root, "config", "commit.gpgSign", "false")
    _git(root, "config", "core.hooksPath", "/dev/null")
    (root / "README.md").write_text("stage fixture\n")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "test: create base revision")
    return _git(root, "rev-parse", "HEAD")


def _register_workspace(workspace_root: Path, key: str, base: str, generation: int) -> None:
    """Create the stage worktree and its registration sidecar before session start."""
    workspace = workspace_root / key
    _git(workspace_root, "worktree", "add", "--detach", str(workspace), base)
    receipts = workspace_root / ".stage-receipts"
    receipts.mkdir(exist_ok=True)
    (receipts / f"{key}.json").write_text(
        json.dumps(
            {
                "schema": WORKSPACE_SCHEMA,
                "workspaceKey": key,
                "generation": generation,
                "baseRevision": base,
            }
        )
    )


def _command(
    *,
    worker_id: str,
    pool_id: str,
    host_id: str,
    allocation_id: str,
    generation: int,
    issue: int,
    key: str,
    base: str,
    command_id: str = "stage-1",
) -> dict[str, Any]:
    return {
        "schema": "hi/fleet/stage/v1",
        "commandId": command_id,
        "idempotencyKey": f"key-{command_id}",
        "generation": generation,
        "repository": "HomericIntelligence/Hephaestus",
        "issue": issue,
        "stage": "implementation",
        "planSha256": None,
        "baseRevision": base,
        "branch": f"{issue}-stage",
        "workspaceKey": key,
        "promptRef": "b" * 32,
        "promptSha256": __import__("hashlib").sha256(PROMPT.encode()).hexdigest(),
        "budgets": {"deadlineSeconds": 30, "testTimeoutSeconds": 5, "maxTurns": 1},
        "assignment": {
            "workerId": worker_id,
            "poolId": pool_id,
            "host": host_id,
            "allocationId": allocation_id,
            "generation": generation,
        },
    }


def _start_message(worker_id: str, key: str, issue: int, generation: int) -> dict[str, Any]:
    return {
        "schema": "hi/fleet/v1",
        "commandId": f"start-{key}",
        "idempotencyKey": f"start-{key}",
        "generation": generation,
        "targetKind": "sessions",
        "targetId": f"session-{key}",
        "operation": "start",
        "workerId": worker_id,
        "payload": {
            "workspace": key,
            "permissions": "fleet",
            "agentId": "agent-1",
            "taskId": f"task-{key}",
            "executionId": f"execution-{key}",
            "stage": "implementation",
            "issueRefs": [f"HomericIntelligence/Hephaestus#{issue}"],
        },
    }


def _run_stage_message(command: dict[str, Any]) -> dict[str, Any]:
    return {
        **command,
        "operation": "run-stage",
        "promptBody": PROMPT,
        "testCommand": TEST_COMMAND,
    }


class Worker:
    """One launched harness subprocess with its isolated directories."""

    def __init__(
        self,
        root: Path,
        index: int,
        *,
        generation: int = 7,
        issue: int = 3915,
    ) -> None:
        self.index = index
        self.issue = issue
        self.generation = generation
        self.worker_id = f"worker-{index}"
        self.pool_id = "local"
        self.host_id = "laptop"
        self.allocation_id = f"allocation-{index}"
        self.key = f"issue-{issue}-{index}"
        self.root = root / f"worker-{index}"
        self.state_dir = self.root / "state"
        self.workspace_root = self.root / "workspace"
        self.codex_home = self.root / "codex"
        self.base = _setup_source(self.workspace_root)
        self.socket_path = self.state_dir / "worker.sock"
        self._process: subprocess.Popen[bytes] | None = None

    def launch(self) -> None:
        _register_workspace(self.workspace_root, self.key, self.base, self.generation)
        command = [
            sys.executable,
            str(HARNESS),
            "--state-dir",
            str(self.state_dir),
            "--workspace-root",
            str(self.workspace_root),
            "--codex-home",
            str(self.codex_home),
            "--worker-id",
            self.worker_id,
            "--pool-id",
            self.pool_id,
            "--host-id",
            self.host_id,
            "--generation",
            str(self.generation),
            "--capacity",
            "1",
            "--allocation-id",
            self.allocation_id,
            "--provider",
            str(PROVIDER),
        ]
        self._clear_stale_socket()
        self._process = subprocess.Popen(command, env=git_environment())
        self._wait_for_socket()

    def _clear_stale_socket(self) -> None:
        """Remove a socket file left behind by a killed worker before relaunch."""
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink(missing_ok=True)

    def _wait_for_socket(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError(f"worker {self.worker_id} exited early")
            if self._socket_connectable():
                return
            time.sleep(0.1)
        raise RuntimeError(f"worker {self.worker_id} socket never appeared")

    def _socket_connectable(self) -> bool:
        """Probe a real AF_UNIX connect, not just file existence.

        A SIGKILLed worker leaves a stale socket file behind. Existence alone is
        not enough; the new server must be listening before ``exchange`` connects.
        """
        if not self.socket_path.exists():
            return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.5)
            probe.connect(str(self.socket_path))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def exchange(self, message: dict[str, Any], *, timeout: float = 40.0) -> dict[str, Any]:
        return worker_cli.exchange(self.state_dir, message, timeout=timeout)

    def start_session(self) -> dict[str, Any]:
        return self.exchange(_start_message(self.worker_id, self.key, self.issue, self.generation))

    def run_stage(self, command: dict[str, Any]) -> dict[str, Any]:
        return self.exchange(_run_stage_message(command))

    def publish_records(self, name: str) -> list[dict[str, Any]]:
        log = self.state_dir / "publish-log.json"
        if not log.exists():
            return []
        return [
            json.loads(line)
            for line in log.read_text().splitlines()
            if line.strip() and json.loads(line).get("name") == name
        ]

    def provider_process_count(self) -> int:
        """Count provider process starts, not provider turns.

        The fixture wrapper writes one marker for the ``--version`` probe and one
        for the app-server process, so each worker start adds two records. A
        replayed stage turn speaks over the existing app-server pipe and adds
        none.
        """
        marker = self.state_dir / "provider-calls.jsonl"
        if not marker.exists():
            return 0
        return sum(1 for line in marker.read_text().splitlines() if line.strip())

    def turn_count(self) -> int:
        """Count admitted provider turns recorded by the harness ``_input`` wrapper."""
        marker = self.state_dir / "turn-calls.jsonl"
        if not marker.exists():
            return 0
        return sum(1 for line in marker.read_text().splitlines() if line.strip())

    def journal_record_count(self, kind: str, key: str) -> int:
        """Count retained journal records of one ``kind`` for one idempotency key."""
        return sum(1 for record in self.journal_command_records(key) if record.get("kind") == kind)

    def journal_records(self) -> list[dict[str, Any]]:
        """Read complete journal records while the worker can still append.

        ``poll()`` can append a record after a command reply. A read during
        that write can see a trailing line without its newline, so discard it
        instead of raising ``JSONDecodeError``.
        """
        journal = self.state_dir / "receipts.jsonl"
        if not journal.exists():
            return []
        data = journal.read_bytes()
        if data and not data.endswith(b"\n"):
            data = data[: data.rfind(b"\n") + 1]
        return [json.loads(line) for line in data.splitlines() if line.strip()]

    def journal_command_records(self, key: str) -> list[dict[str, Any]]:
        """Return retained intent and receipt records for one idempotency key.

        ``poll()`` can append session or event records after a command
        response, so compare the command records, not the raw journal bytes.
        """
        return [
            record
            for record in self.journal_records()
            if record.get("kind") in {"intent", "receipt"}
            and record.get("value", {}).get("key") == key
        ]

    def runtime_pid(self) -> int | None:
        """Return the last provider pid retained in the journal, if any."""
        pid: int | None = None
        for record in self.journal_records():
            if record.get("kind") == "runtime":
                pid = record.get("value", {}).get("pid")
        return pid

    def kill(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.send_signal(signal.SIGKILL)
            self._process.wait(timeout=10)

    def _wait_for_provider_exit(self, timeout: float = 30.0) -> None:
        """Wait for the prior provider process to exit after the harness is killed.

        The provider runs in its own session and exits on stdin EOF, but
        teardown is asynchronous. A relaunch that races the old provider fails
        preflight while the old runtime pid is alive, or fails to acquire the
        authentication lock. ``process_running`` treats an unreaped zombie as
        dead, because a container PID 1 can keep the zombie visible.
        """
        pid = self.runtime_pid()
        if pid is None:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not process_running(pid):
                return
            time.sleep(0.05)
        raise RuntimeError(f"prior provider pid {pid} did not exit")

    def restart(self) -> None:
        """Relaunch a fresh harness process against the same state directory."""
        self._wait_for_provider_exit()
        command = [
            sys.executable,
            str(HARNESS),
            "--state-dir",
            str(self.state_dir),
            "--workspace-root",
            str(self.workspace_root),
            "--codex-home",
            str(self.codex_home),
            "--worker-id",
            self.worker_id,
            "--pool-id",
            self.pool_id,
            "--host-id",
            self.host_id,
            "--generation",
            str(self.generation),
            "--capacity",
            "1",
            "--allocation-id",
            self.allocation_id,
            "--provider",
            str(PROVIDER),
        ]
        self._clear_stale_socket()
        self._process = subprocess.Popen(command, env=git_environment())
        self._wait_for_socket()


@pytest.fixture
def workers(tmp_path: Path):
    """Yield three launched single-host workers with isolated state directories."""
    root = _short_root("workers")
    try:
        created = [Worker(root, index) for index in range(3)]
        for worker in created:
            worker.launch()
        yield created
    finally:
        for worker in locals().get("created", []):
            worker.kill()
        _remove(root)


@pytest.fixture
def short_root():
    """Yield one short private base directory and remove it afterwards."""
    root = _short_root("single")
    try:
        yield root
    finally:
        _remove(root)


def _short_root(kind: str) -> Path:
    """Return a short private base directory so AF_UNIX socket paths fit."""
    import tempfile

    base = Path(tempfile.mkdtemp(prefix=f"heph-{kind}-"))
    base.chmod(0o700)
    return base


def _remove(root: Path) -> None:
    import shutil

    shutil.rmtree(root, ignore_errors=True)


def test_three_workers_run_concurrently_in_isolation(workers: list[Worker]) -> None:
    """Each worker completes its own stage without touching another worker's state."""
    sockets = {worker.socket_path for worker in workers}
    assert len(sockets) == 3, "each worker must own a distinct Unix socket"

    def run(worker: Worker) -> dict[str, Any]:
        worker.start_session()
        command = _command(
            worker_id=worker.worker_id,
            pool_id=worker.pool_id,
            host_id=worker.host_id,
            allocation_id=worker.allocation_id,
            generation=worker.generation,
            issue=worker.issue,
            key=worker.key,
            base=worker.base,
        )
        return worker.run_stage(command)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, workers))

    for worker, result in zip(workers, results, strict=True):
        assert result["status"] == "completed", result
        # The receipt routes to this worker's own session, not another's.
        assert result["eventId"].startswith(f"{worker.worker_id}:"), result["eventId"]
        assert result["targetId"] == f"session-{worker.key}", result["targetId"]
        # Each worker records publish side effects only in its own state dir.
        # A single push per worker is the isolation guard: if the publish path
        # were shared, one worker's log would accumulate every worker's push.
        pushes = worker.publish_records("push")
        assert len(pushes) == 1, f"{worker.worker_id} pushes={len(pushes)}"
        assert pushes[0]["branch"] == f"{worker.issue}-stage"

    # Distinct journals: each state dir holds only its own journal files, and
    # no two workers share a socket, spool, or publish log.
    journals = {worker.state_dir for worker in workers}
    assert len(journals) == 3
    assert len({worker.socket_path for worker in workers}) == 3


def test_stale_generation_is_rejected(workers: list[Worker]) -> None:
    """A command carrying a generation the worker does not own is refused."""
    worker = workers[0]
    worker.start_session()
    command = _command(
        worker_id=worker.worker_id,
        pool_id=worker.pool_id,
        host_id=worker.host_id,
        allocation_id=worker.allocation_id,
        generation=worker.generation + 1,  # stale: worker owns `generation`
        issue=worker.issue,
        key=worker.key,
        base=worker.base,
    )
    result = worker.run_stage(command)
    # A stale generation is refused as a non-completed stage result, not an
    # exception; the worker must not publish anything for it. The reject path
    # returns an error envelope without a status key, so read it defensively.
    assert result.get("status") != "completed"
    assert worker.publish_records("push") == []


def test_restart_replays_journal_without_reexecuting() -> None:
    """A killed worker restarts and replays the recorded result without re-running.

    ``turn_count`` counts admitted provider turns through the harness
    ``_input`` wrapper, so a second turn is visible even when it speaks over an
    existing app-server pipe. The unchanged intent and receipt records for the
    key and the one-intent/one-receipt counts also prove that no new command
    record was written. ``provider_process_count`` guards against a relaunched
    provider process only.
    """
    root = _short_root("single")
    worker = Worker(root, 0)
    worker.launch()
    try:
        worker.start_session()
        command = _command(
            worker_id=worker.worker_id,
            pool_id=worker.pool_id,
            host_id=worker.host_id,
            allocation_id=worker.allocation_id,
            generation=worker.generation,
            issue=worker.issue,
            key=worker.key,
            base=worker.base,
        )
        first = worker.run_stage(command)
        assert first["status"] == "completed"
        key = command["idempotencyKey"]
        assert worker.journal_record_count("intent", key) == 1
        assert worker.journal_record_count("receipt", key) == 1
        assert worker.turn_count() == 1
        # The harness reads the stage worktree, not a parent repository that an
        # inherited GIT_DIR would name.
        commits = worker.publish_records("commit")
        assert len(commits) == 1, commits
        assert commits[0]["sha"] == worker.base, commits[0]

        worker.kill()
        worker.restart()
        # Bind the baseline after the restart. The relaunch appends its own
        # session and runtime records and spawns one provider process pair, so a
        # baseline taken before the restart would blame that start on the replay.
        command_records_before = worker.journal_command_records(key)
        provider_before = worker.provider_process_count()
        turns_before = worker.turn_count()
        pushes_before = len(worker.publish_records("push"))

        # Replaying the same admitted command must return the retained receipt
        # without re-executing the provider turn or appending command records.
        replay = worker.run_stage(command)
        assert replay == first
        assert worker.journal_command_records(key) == command_records_before
        assert worker.turn_count() == turns_before, "provider turn re-executed on replay"
        assert worker.provider_process_count() == provider_before, "provider restarted on replay"
        assert len(worker.publish_records("push")) == pushes_before, "duplicate push on replay"
        assert worker.journal_record_count("intent", key) == 1
        assert worker.journal_record_count("receipt", key) == 1
    finally:
        worker.kill()
        _remove(root)
