"""Tests for the live agent subprocess-group registry (#2059, #2966)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hephaestus.automation import subprocess_registry as reg

_IGNORES_SIGTERM = (
    "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(60)"
)
_ACCEPTS_SIGTERM = "import time; print('ready', flush=True); time.sleep(60)"


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """Each test starts and ends with an empty, open registry."""
    reg._shutdown_started = False
    reg.terminate_all()
    reg.force_kill()
    yield
    reg.terminate_all()
    reg.force_kill()
    reg._shutdown_started = False


skip_no_pg = pytest.mark.skipif(not reg.supported(), reason="process groups unavailable")


def _spawn(script: str) -> subprocess.Popen[str]:
    """Start a child that leads its own process group and wait for readiness."""
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        start_new_session=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    return proc


def _stop(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)


class _Owner(threading.Thread):
    """Hold one process group the way a worker holds a live child."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        super().__init__(daemon=True)
        self.proc = proc
        self.released = threading.Event()

    def run(self) -> None:
        with reg.track_process_group(self.proc.pid):
            while self.proc.poll() is None:
                time.sleep(0.01)
        self.released.set()


def _held(proc: subprocess.Popen[str]) -> _Owner:
    """Start an owner thread and wait until its group is registered."""
    owner = _Owner(proc)
    owner.start()
    deadline = time.monotonic() + 10
    while reg.live_count() == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert reg.live_count() == 1, "owner did not register its process group"
    return owner


def test_empty_registry_signals_nothing() -> None:
    """Every sweep is a safe no-op when nothing is tracked."""
    assert reg.terminate_all() == 0
    assert reg.force_kill() == ()
    assert reg.escalate() == ()
    assert reg.live_count() == 0


@skip_no_pg
def test_track_registers_and_unregisters_on_exit() -> None:
    """A tracked pid is live inside the block and gone after it."""
    proc = _spawn(_ACCEPTS_SIGTERM)
    try:
        with reg.track_process_group(proc.pid):
            assert reg.live_count() == 1
        # Context exit unregisters even though the child is still alive.
        assert reg.live_count() == 0
    finally:
        _stop(proc)


@skip_no_pg
def test_terminate_all_releases_a_group_that_honours_sigterm() -> None:
    """A child that exits on SIGTERM releases its group inside the bound."""
    proc = _spawn(_ACCEPTS_SIGTERM)
    owner = _held(proc)
    try:
        assert reg.terminate_all(wait_s=10.0) == 1

        assert owner.released.wait(timeout=10)
        assert reg.live_count() == 0
        assert proc.returncode is not None
        assert proc.returncode != 0  # terminated by signal
    finally:
        _stop(proc)


@skip_no_pg
def test_terminate_all_keeps_a_group_that_ignores_sigterm() -> None:
    """An unresponsive child stays a kill target after the first signal."""
    proc = _spawn(_IGNORES_SIGTERM)
    pgid = os.getpgid(proc.pid)
    owner = _held(proc)
    try:
        assert reg.terminate_all() == 1

        time.sleep(0.2)
        assert reg.live_count() == 1  # still owned, so a later sweep can kill it
        assert proc.poll() is None
        assert not owner.released.is_set()

        assert reg.escalate(grace_s=0.3) == (pgid,)
        assert owner.released.wait(timeout=10)
    finally:
        _stop(proc)


@skip_no_pg
def test_escalate_sigkills_a_group_that_ignores_sigterm() -> None:
    """The bounded escalation stops a child that survives SIGTERM."""
    proc = _spawn(_IGNORES_SIGTERM)
    pgid = os.getpgid(proc.pid)
    owner = _held(proc)
    started = time.monotonic()
    try:
        killed = reg.escalate(grace_s=0.3)
        assert owner.released.wait(timeout=10)
    finally:
        _stop(proc)

    assert killed == (pgid,)
    assert reg.live_count() == 0
    assert time.monotonic() - started < 10
    assert proc.returncode != 0


@skip_no_pg
def test_escalate_leaves_a_well_behaved_child_alone() -> None:
    """A child that honours SIGTERM never receives SIGKILL."""
    proc = _spawn(_ACCEPTS_SIGTERM)
    owner = _held(proc)
    try:
        assert reg.escalate(grace_s=10.0) == ()
        assert owner.released.wait(timeout=10)
    finally:
        _stop(proc)
    assert reg.live_count() == 0


@skip_no_pg
def test_force_kill_stops_and_forgets_a_tracked_group() -> None:
    """A repeated teardown can SIGKILL what the first sweep left behind."""
    proc = _spawn(_IGNORES_SIGTERM)
    pgid = os.getpgid(proc.pid)
    owner = _held(proc)
    try:
        assert reg.force_kill() == (pgid,)
        assert owner.released.wait(timeout=10)
        assert proc.returncode != 0
        assert reg.live_count() == 0
        # A repeat call has no target and does not fail.
        assert reg.force_kill() == ()
    finally:
        _stop(proc)


@skip_no_pg
def test_late_registration_is_owned_by_the_next_sweep() -> None:
    """A child that starts after teardown begins is still a kill target."""
    reg.begin_shutdown()
    assert reg.shutdown_started() is True
    proc = _spawn(_IGNORES_SIGTERM)
    pgid = os.getpgid(proc.pid)
    reg._register(pgid)
    try:
        assert reg.live_count() == 1
        assert reg.force_kill() == (pgid,)
        proc.wait(timeout=10)
        assert proc.returncode != 0
    finally:
        _stop(proc)


@skip_no_pg
def test_terminate_all_skips_already_exited_group() -> None:
    """A group whose leader already exited is skipped without error."""
    proc = subprocess.Popen([sys.executable, "-c", ""], start_new_session=True)
    pgid = os.getpgid(proc.pid)
    proc.wait(timeout=5)
    reg._register(pgid)

    # No exception even though the group is gone; count may be 0 or 1.
    signalled = reg.terminate_all()

    assert signalled in (0, 1)
    assert reg.live_count() == (0 if signalled == 0 else 1)


def test_no_process_groups_platform_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a platform without killpg, every entry point is inert."""
    monkeypatch.setattr(reg, "_HAVE_KILLPG", False)
    with reg.track_process_group(999999):
        assert reg.live_count() == 0
    assert reg.terminate_all() == 0
    assert reg.escalate() == ()
    assert reg.force_kill() == ()


@pytest.mark.parametrize("pid", [0, -1, -100])
def test_process_alive_rejects_nonpositive_pid_before_signal(pid: int) -> None:
    """A nonpositive pid cannot address a process group or the calling process."""
    with pytest.raises(ValueError, match="positive"):
        reg.process_alive(pid)


def test_process_alive_maps_only_missing_process_to_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signal permission and unexpected OS errors retain their distinct meanings."""
    calls: list[tuple[int, int]] = []

    def permitted(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        raise PermissionError

    monkeypatch.setattr(os, "kill", permitted)
    assert reg.process_alive(123) is True
    assert calls == [(123, 0)]

    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)
    assert reg.process_alive(123) is True

    def missing(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", missing)
    assert reg.process_alive(123) is False

    def failed(_pid: int, _sig: int) -> None:
        raise OSError("injected signal failure")

    monkeypatch.setattr(os, "kill", failed)
    with pytest.raises(OSError, match="injected signal failure"):
        reg.process_alive(123)


def test_process_running_reports_an_unreaped_child_as_stopped() -> None:
    """A zombie has exited, so a retained pid must not read as running."""
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                fields = Path(f"/proc/{child.pid}/stat").read_text().rsplit(")", 1)[-1].split()
            except OSError:
                pytest.skip("procfs is unavailable")
            if fields and fields[0] == "Z":
                break
            time.sleep(0.01)
        else:
            pytest.fail("child did not become a zombie")
        assert reg.process_alive(child.pid) is True
        assert reg.process_running(child.pid) is False
        # The child leads its own group, so this group holds one zombie only.
        assert reg.process_group_running(child.pid) is False
    finally:
        child.wait()


@pytest.mark.parametrize("state", [b"Z", b"X", b"x"])
def test_process_running_reports_each_terminal_state_as_stopped(
    monkeypatch: pytest.MonkeyPatch, state: bytes
) -> None:
    """The kernel can report a dead task as Z, X, or x."""

    class _StatPath:
        def __init__(self, _path: str) -> None:
            pass

        def read_bytes(self) -> bytes:
            return b"123 (dead task) " + state + b" 1 123 123 0 -1 0"

    monkeypatch.setattr(reg, "_HAVE_PROCFS", True)
    monkeypatch.setattr(reg, "Path", _StatPath)
    monkeypatch.setattr(reg, "process_alive", lambda _pid: True)

    assert reg.process_running(123) is False


def test_process_running_keeps_the_signal_result_for_an_unreadable_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable procfs entry must not turn a live signal probe into dead."""

    class _UnreadablePath:
        def __init__(self, _path: str) -> None:
            pass

        def read_bytes(self) -> bytes:
            raise PermissionError

    monkeypatch.setattr(reg, "Path", _UnreadablePath)
    monkeypatch.setattr(reg, "process_alive", lambda _pid: True)

    assert reg.process_running(123) is True


def test_process_running_reports_a_vanished_entry_as_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process that vanishes between probes is not running."""

    class _VanishedPath:
        def __init__(self, _path: str) -> None:
            pass

        def read_bytes(self) -> bytes:
            raise FileNotFoundError

    monkeypatch.setattr(reg, "_HAVE_PROCFS", True)
    monkeypatch.setattr(reg, "Path", _VanishedPath)
    monkeypatch.setattr(reg, "process_alive", lambda _pid: True)

    assert reg.process_running(123) is False


def test_process_running_accepts_a_non_utf8_process_name() -> None:
    """Procfs comm bytes are not UTF-8, so the liveness read must use bytes."""
    if sys.platform != "linux":
        pytest.skip("procfs is a Linux interface")
    script = (
        "import ctypes,time;"
        "libc=ctypes.CDLL(None,use_errno=True);"
        "name=ctypes.create_string_buffer(b'bad\\xff\\xfename');"
        "libc.prctl(15,ctypes.byref(name),0,0,0);"
        "time.sleep(60)"
    )
    child = subprocess.Popen([sys.executable, "-c", script])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                raw = Path(f"/proc/{child.pid}/stat").read_bytes()
            except FileNotFoundError:
                pytest.skip("procfs is unavailable")
            if b"\xff" in raw:
                break
            time.sleep(0.01)
        else:
            pytest.skip("the fixture could not set a non-UTF-8 process name")
        assert reg.process_running(child.pid) is True
    finally:
        child.kill()
        child.wait()


def test_process_running_uses_the_signal_probe_without_procfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host without procfs must report a live process as running."""
    monkeypatch.setattr(reg, "_HAVE_PROCFS", False)
    monkeypatch.setattr(reg, "process_alive", lambda _pid: True)

    assert reg.process_running(123) is True

    monkeypatch.setattr(reg, "process_alive", lambda _pid: False)

    assert reg.process_running(123) is False


def test_process_start_time_identifies_a_running_process() -> None:
    """The start time separates two processes that hold the same ID."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    try:
        start_time = reg.process_start_time(child.pid)
        if start_time is None:
            pytest.skip("procfs is unavailable")
        assert start_time > 0
        assert reg.process_start_time(os.getpid()) is not None
    finally:
        child.kill()
        child.wait()
    # The ID can be reused after the child exits. A reused ID names a
    # different process, so its start time differs from the child's.
    final = reg.process_start_time(child.pid)
    assert final is None or final != start_time


def test_process_start_time_rejects_a_nonpositive_pid() -> None:
    """A nonpositive ID cannot name a process."""
    with pytest.raises(ValueError, match="pid must be positive"):
        reg.process_start_time(0)


@skip_no_pg
def test_process_group_running_reports_a_live_group_without_procfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful group probe must keep a live group reported as running."""
    monkeypatch.setattr(reg, "_HAVE_PROCFS", False)
    monkeypatch.setattr(os, "killpg", lambda _pgid, _sig: None)

    assert reg.process_group_running(123) is True


@skip_no_pg
def test_process_group_running_reports_a_missing_group_without_procfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group probe that finds no group reports the group as stopped."""

    def _missing(_pgid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(reg, "_HAVE_PROCFS", False)
    monkeypatch.setattr(os, "killpg", _missing)

    assert reg.process_group_running(123) is False


class _LiveMemberPath:
    """Serve one fixed procfs stat record for each process ID."""

    def __init__(self, _path: str) -> None:
        pass

    def read_bytes(self) -> bytes:
        return b"123 (group member) S 1 123 123 0 -1 0"


class _UnreadableMemberPath:
    """Refuse each procfs read, as for a foreign group."""

    def __init__(self, _path: str) -> None:
        pass

    def read_bytes(self) -> bytes:
        raise PermissionError


@skip_no_pg
@pytest.mark.parametrize("state", [b"Z", b"X", b"x"])
def test_process_group_running_reports_a_readable_dead_member_after_denial(
    monkeypatch: pytest.MonkeyPatch, state: bytes
) -> None:
    """A readable terminal member proves that the denied group has exited."""

    def _denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    class _TerminalPath:
        def __init__(self, _path: str) -> None:
            pass

        def read_bytes(self) -> bytes:
            return b"123 (group member) " + state + b" 1 123 123 0 -1 0"

    monkeypatch.setattr(reg, "_HAVE_PROCFS", True)
    monkeypatch.setattr(os, "killpg", _denied)
    monkeypatch.setattr(os, "listdir", lambda _path: ["123"])
    monkeypatch.setattr(reg, "Path", _TerminalPath)

    assert reg.process_group_running(123) is False


@skip_no_pg
def test_process_group_running_keeps_true_when_a_denied_group_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable member can run, so denial keeps the conservative result."""

    def _denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(reg, "_HAVE_PROCFS", True)
    monkeypatch.setattr(os, "killpg", _denied)
    monkeypatch.setattr(os, "listdir", lambda _path: ["123"])
    monkeypatch.setattr(reg, "Path", _UnreadableMemberPath)

    assert reg.process_group_running(123) is True


@skip_no_pg
def test_process_group_running_keeps_true_for_a_terminal_and_unreadable_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readable dead member does not clear an unreadable live member."""

    def _denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    class _MixedPath:
        """Serve one dead group member and refuse one foreign member."""

        def __init__(self, path: str) -> None:
            self._path = path

        def read_bytes(self) -> bytes:
            if self._path.endswith("/999/stat"):
                raise PermissionError
            return b"123 (group member) Z 1 123 123 0 -1 0"

    monkeypatch.setattr(reg, "_HAVE_PROCFS", True)
    monkeypatch.setattr(os, "killpg", _denied)
    monkeypatch.setattr(os, "listdir", lambda _path: ["123", "999"])
    monkeypatch.setattr(reg, "Path", _MixedPath)

    assert reg.process_group_running(123) is True


@skip_no_pg
def test_process_group_running_reports_a_live_member_after_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A readable live member keeps a denied group reported as running."""

    def _denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(reg, "_HAVE_PROCFS", True)
    monkeypatch.setattr(os, "killpg", _denied)
    monkeypatch.setattr(os, "listdir", lambda _path: ["123"])
    monkeypatch.setattr(reg, "Path", _LiveMemberPath)

    assert reg.process_group_running(123) is True


@skip_no_pg
def test_process_group_running_sees_a_descendant_after_leader_exit() -> None:
    """A tool descendant keeps the group alive after its leader exits."""
    script = (
        "import subprocess,sys;"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
        "print('ready',flush=True)"
    )
    proc = _spawn(script)
    pgid = proc.pid
    try:
        proc.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not reg.process_running(pgid):
                break
            time.sleep(0.01)
        assert reg.process_running(pgid) is False
        assert reg.process_group_running(pgid) is True
        assert reg.stop_process_group(pgid, wait_s=1.0) is True
        assert reg.process_group_running(pgid) is False
    finally:
        reg.stop_process_group(pgid, wait_s=1.0)
        _stop(proc)


def test_process_alive_sleeping_child() -> None:
    """A live child needs no output to pass the liveness predicate."""
    proc = _spawn(_ACCEPTS_SIGTERM)
    try:
        assert reg.process_alive(proc.pid) is True
        assert proc.poll() is None
        assert reg.process_alive(proc.pid) is True
    finally:
        _stop(proc)
    assert reg.process_alive(proc.pid) is False


@skip_no_pg
def test_stop_process_group_escalates_to_sigkill() -> None:
    """A child that ignores SIGTERM must die on the SIGKILL escalation."""
    proc = _spawn(_IGNORES_SIGTERM)
    try:
        assert reg.stop_process_group(proc.pid, wait_s=0.2) is True
        assert reg.process_group_running(proc.pid) is False
    finally:
        _stop(proc)


@skip_no_pg
def test_stop_process_group_reports_an_unconfirmed_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group that survives both signals is reported as not stopped."""
    monkeypatch.setattr(reg, "process_group_running", lambda _pgid: True)
    monkeypatch.setattr(os, "killpg", lambda _pgid, _sig: None)

    assert reg.stop_process_group(123, wait_s=0.01) is False


@skip_no_pg
def test_stop_process_group_reports_a_denied_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Access denial leaves the group unconfirmed instead of raising."""
    monkeypatch.setattr(reg, "process_group_running", lambda _pgid: True)
    signs: list[int] = []

    def _deny_kill(_pgid: int, sign: int) -> None:
        signs.append(sign)
        if sign == signal.SIGKILL:
            raise PermissionError

    monkeypatch.setattr(os, "killpg", _deny_kill)

    assert reg.stop_process_group(123, wait_s=0.01) is False
    assert signs == [signal.SIGTERM, signal.SIGKILL]
