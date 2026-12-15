"""Retain provider ownership across incomplete worker startup."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hephaestus.fleet.journal import WorkerJournal
from hephaestus.fleet.provider import ProviderError
from hephaestus.fleet.worker import FleetWorker
from hephaestus.utils.subprocess_registry import process_alive, process_start_time

pytestmark = pytest.mark.precommit
FIXTURE = Path(__file__).parents[2] / "fixtures" / "fleet_provider.py"


@pytest.fixture
def unstarted_worker(tmp_path: Path) -> Iterator[FleetWorker]:
    """Prepare a worker that can run only the deterministic protocol fixture."""
    workspace = tmp_path / "workspaces"
    workspace.mkdir()
    codex_home = tmp_path / "codex"
    codex_home.mkdir(mode=0o700)
    worker = FleetWorker(
        state_dir=tmp_path / "worker",
        workspace_root=workspace,
        codex_home=codex_home,
        worker_id="startup-worker",
        pool_id="fixture-pool",
        host_id="fixture-host",
        generation=1,
        capacity=2,
        provider_command=[sys.executable, "-u", str(FIXTURE)],
    )
    # The protocol fixture uses temporary storage and performs no model or tool work.
    worker.storage_guard = lambda: None
    try:
        yield worker
    finally:
        worker.close()


def _wait_for_zombie(pid: int, timeout: float = 5.0) -> None:
    """Wait until a child exits but its parent has not reaped it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()
        except OSError:
            pytest.skip("procfs is unavailable")
        if fields and fields[0] == "Z":
            return
        time.sleep(0.01)
    pytest.fail("child did not become a zombie")


def _process_state(pid: int) -> bytes | None:
    """Return one process state byte, or None when procfs has no entry."""
    try:
        return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[-1].split()[0]
    except (FileNotFoundError, IndexError):
        return None


def _wait_for_terminal_state(pid: int, timeout: float = 5.0) -> bool:
    """Wait until a process can no longer execute."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _process_state(pid) in {None, b"Z", b"X", b"x"}:
            return True
        time.sleep(0.01)
    return False


def test_preflight_stops_descendants_after_a_killed_leader(
    unstarted_worker: FleetWorker,
) -> None:
    """A tool descendant in the retained group must not outlive a restart fence."""
    if sys.platform != "linux" or not Path("/proc/self/stat").exists():
        pytest.skip("procfs is unavailable")
    worker = unstarted_worker
    worker.provider.start()
    process = worker.provider.process
    assert process is not None
    result = worker.provider.request(
        "turn/start",
        {
            "threadId": "unused",
            "input": [{"type": "text", "text": "orphan"}],
        },
    )
    child_pid = result["childPid"]
    process.wait(timeout=5)
    worker.journal.append("runtime", {"pid": process.pid})
    assert _process_state(child_pid) not in {None, b"Z", b"X", b"x"}

    worker.preflight()

    assert _wait_for_terminal_state(child_pid), "retained descendant still executes"


def test_preflight_rejects_a_running_provider(unstarted_worker: FleetWorker) -> None:
    """A retained runtime pid that still runs blocks the new provider."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        unstarted_worker.journal.append("runtime", {"pid": child.pid})
        with pytest.raises(RuntimeError, match="prior_provider_may_be_running"):
            unstarted_worker.preflight()
    finally:
        child.kill()
        child.wait()


def test_preflight_rejects_a_reused_provider_pid(unstarted_worker: FleetWorker) -> None:
    """A retained pid that names another process must not receive a signal."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        current = process_start_time(child.pid)
        if current is None:
            pytest.skip("procfs start time is unavailable")
        unstarted_worker.journal.append("runtime", {"pid": child.pid, "startTime": current + 1})
        with pytest.raises(RuntimeError, match="prior_provider_pid_reused"):
            unstarted_worker.preflight()
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_preflight_ignores_an_unreaped_provider_zombie(unstarted_worker: FleetWorker) -> None:
    """A zombie provider holds no lock, so preflight must not block a restart."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        _wait_for_zombie(child.pid)
        assert process_alive(child.pid) is True
        unstarted_worker.journal.append("runtime", {"pid": child.pid})
        unstarted_worker.preflight()
    finally:
        child.wait()


def test_start_records_uncertainty_before_provider_launch(
    unstarted_worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash during provider startup must leave a durable reconciliation marker."""
    worker = unstarted_worker
    original_start = worker.provider.start

    def observe_start() -> None:
        assert worker.journal.runtime_uncertain is True
        assert worker.journal.runtime_pid is None
        records = [
            json.loads(line)
            for line in (worker.journal.directory / "receipts.jsonl").read_text().splitlines()
        ]
        assert records[-1] == {"kind": "runtime", "value": {"pid": None, "uncertain": True}}
        original_start()

    monkeypatch.setattr(worker.provider, "start", observe_start)
    worker.start()
    assert worker.provider.process is not None
    assert worker.provider.version == "0.153.4"
    providers = [
        record["value"] for record in worker.journal.records if record["kind"] == "provider"
    ]
    assert providers == [{"name": "codex", "version": "0.153.4"}]
    assert worker.journal.runtime_pid == worker.provider.process.pid
    assert worker.journal.runtime_start_time == process_start_time(worker.provider.process.pid)
    assert worker.journal.runtime_uncertain is False


@pytest.mark.parametrize("failure_point", ["provider-start", "pid-receipt"])
@pytest.mark.parametrize("cleanup", ["confirmed", "uncertain", "raises"])
def test_partial_start_persists_cleanup_outcome(
    unstarted_worker: FleetWorker,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    cleanup: str,
) -> None:
    """A failed start must retain uncertain ownership until cleanup is confirmed."""
    worker = unstarted_worker
    original_start = worker.provider.start
    original_append = worker.journal.append
    original_close = worker.provider.close

    def fail_after_launch() -> None:
        original_start()
        raise ProviderError("fixture_start_failure")

    def fail_pid_receipt(kind: str, value: dict[str, Any]) -> None:
        if kind == "runtime" and value.get("pid") is not None:
            raise OSError("fixture_pid_receipt_failure")
        original_append(kind, value)

    def observe_cleanup() -> bool:
        # The real fixture is stopped even when the test reports an uncertain result.
        assert original_close() is True
        if cleanup == "raises":
            raise ProviderError("fixture_cleanup_failure")
        return cleanup == "confirmed"

    if failure_point == "provider-start":
        monkeypatch.setattr(worker.provider, "start", fail_after_launch)
        failure: type[Exception] = ProviderError
        message = "fixture_start_failure"
    else:
        monkeypatch.setattr(worker.journal, "append", fail_pid_receipt)
        failure = OSError
        message = "fixture_pid_receipt_failure"
    monkeypatch.setattr(worker.provider, "close", observe_cleanup)

    with pytest.raises(failure, match=message):
        worker.start()
    assert worker.provider.process is not None
    state_dir = worker.journal.directory
    if cleanup == "raises":
        with pytest.raises(ProviderError, match="fixture_cleanup_failure"):
            worker.close()
    else:
        worker.close()

    retained = WorkerJournal(state_dir)
    try:
        assert retained.runtime_pid is None
        assert retained.runtime_uncertain is (cleanup != "confirmed")
        assert retained.sessions == {}
    finally:
        retained.close()


def test_failed_preflight_does_not_replace_retained_runtime_evidence(
    unstarted_worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that does not attempt startup must preserve the previous generation."""
    worker = unstarted_worker
    worker.journal.append("generation", {"generation": 2})
    worker.journal.append("runtime", {"pid": None, "uncertain": True})
    path = worker.journal.directory / "receipts.jsonl"
    before = path.read_bytes()
    monkeypatch.setattr(worker.provider, "close", lambda: True)

    with pytest.raises(RuntimeError, match="generation_change_requires_reconciliation"):
        worker.start()
    worker.close()
    assert path.read_bytes() == before
