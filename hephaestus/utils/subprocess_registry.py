"""Track subprocess groups that a host can terminate during shutdown.

A group stays registered until its owner releases it, or until this module
sends ``SIGKILL``. A child that ignores ``SIGTERM`` therefore stays a kill
target for a later escalation instead of leaking out of the registry.

The owner is the code that started the child. It releases the group in the
``finally`` block of :func:`track_process_group` after the child exits. That
release is the signal this module waits on, because it is the only portable
proof that the group is gone: a killed child stays visible as a zombie until
its owner reaps it, so a signal probe cannot tell a zombie from a live process.
The module never calls ``waitpid``, because a competing reap would make the
owning ``Popen`` report success for a child that a signal killed.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

_HAVE_KILLPG = hasattr(os, "killpg") and hasattr(os, "getpgid")
#: True when this host shows process state in procfs. A macOS host has no
#: procfs, so a process-state read cannot work there.
_HAVE_PROCFS = Path("/proc/self/stat").is_file()
_lock = threading.Lock()
_live_pgids: set[int] = set()
_shutdown_started = False

#: Time a child gets to honour ``SIGTERM`` before its group receives ``SIGKILL``.
TERM_GRACE_S = 2.0
_POLL_S = 0.02
#: Procfs states for a task that cannot execute again. ``X``/``x`` mark a dead
#: task that the kernel has not removed yet; ``Z`` marks an unreaped zombie.
_TERMINAL_STATES = frozenset({b"Z", b"X", b"x"})


def supported() -> bool:
    """Return true when POSIX process-group termination is available."""
    return _HAVE_KILLPG


def process_alive(pid: int) -> bool:
    """Return whether a positive process ID can receive a signal.

    A permission error means that the process exists. Only a missing process
    returns false. The probe cannot distinguish a zombie from a live process,
    and a process ID can be reused after its original process exits.

    Args:
        pid: Positive process ID to probe.

    Returns:
        True when the process exists, including when access is denied.

    Raises:
        ValueError: If ``pid`` is not positive.
        OSError: If the operating system reports another probe failure.

    """
    if pid <= 0:
        msg = "pid must be positive"
        raise ValueError(msg)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stat_fields(pid: int) -> list[bytes] | None:
    """Return one process's ``stat`` fields after its parenthesized name.

    The process name can contain spaces, parentheses, and bytes that are not
    valid UTF-8, so this function reads bytes and splits at the last ``)``.

    Args:
        pid: Positive process ID to read.

    Returns:
        The fields after the name, or ``None`` when the process entry vanished.

    Raises:
        OSError: If the entry exists but cannot be read.

    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except FileNotFoundError:
        return None
    return raw.rsplit(b")", 1)[-1].split()


def process_running(pid: int) -> bool:
    """Return whether a positive process ID names a running process.

    Unlike :func:`process_alive`, this function reports false for a task in a
    terminal state. A zombie or dead task holds no resources, so an owner that
    finds an unreaped record must not treat the process as live. A container
    PID 1 often does not reap orphans, and the record can then stay visible.

    A host without procfs cannot show a terminal state. There the function
    returns the signal-probe result, because that result is the only available
    evidence.

    Args:
        pid: Positive process ID to probe.

    Returns:
        True when the process exists and is not in a terminal state. A
        permission error means that the process exists, and an unreadable
        procfs entry keeps the signal probe result.

    Raises:
        ValueError: If ``pid`` is not positive.
        OSError: If the operating system reports a signal probe failure other
            than access denial.

    """
    if not process_alive(pid):
        return False
    if not _HAVE_PROCFS:
        # A signal probe cannot tell a zombie from a live process. Keep its
        # result, because this host has no process state to read.
        return True
    try:
        fields = _stat_fields(pid)
    except OSError:
        return True
    if fields is None:
        # The process vanished between the signal probe and the stat read.
        return False
    return not (fields and fields[0] in _TERMINAL_STATES)


def process_start_time(pid: int) -> int | None:
    """Return one process start time in clock ticks since boot.

    The start time tells two processes with the same ID apart. A retained ID
    from a journal can name a different process after a restart.

    Args:
        pid: Positive process ID to read.

    Returns:
        The start time, or ``None`` when the host has no procfs, and when the
        entry is missing, unreadable, or too short.

    Raises:
        ValueError: If ``pid`` is not positive.

    """
    if pid <= 0:
        msg = "pid must be positive"
        raise ValueError(msg)
    if not _HAVE_PROCFS:
        return None
    try:
        fields = _stat_fields(pid)
    except OSError:
        return None
    if fields is None or len(fields) < 20:
        return None
    try:
        # Stat field 22 counts clock ticks from boot to this process start.
        return int(fields[19])
    except ValueError:
        return None


def process_group_running(pgid: int) -> bool:
    """Return whether a process group has a member that can still execute.

    A zombie keeps its group membership until its owner reaps it, so a signal
    probe cannot tell a group of dead processes from a group with a live tool
    descendant. On a host with procfs this function reads each member state
    from procfs. On a host without procfs it reports the group as running while
    the signal probe succeeds.

    Args:
        pgid: Positive process-group ID to probe.

    Returns:
        True when a group member is not in a terminal state. A signal probe
        that access denies shows that the group exists. The function then reads
        the state of each member. It keeps True when a member is unreadable or
        when it can read no member of the group.

    Raises:
        ValueError: If ``pgid`` is not positive.
        OSError: If the operating system reports a group probe failure other
            than a missing group.

    """
    if pgid <= 0:
        msg = "pgid must be positive"
        raise ValueError(msg)
    if not _HAVE_KILLPG:
        return process_running(pgid)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Access denial proves that the group exists. The procfs scan below
        # gives the state of each member that this process can read.
        logger.debug("process group %s denies the signal probe", pgid)
    if not _HAVE_PROCFS:
        # The signal probe above proved that the group exists, and this host
        # cannot show a terminal member. Do not report a live group as stopped.
        return True
    try:
        entries = os.listdir("/proc")
    except OSError:
        # A signal probe cannot see a zombie, so keep the conservative result.
        return True
    target = str(pgid).encode()
    seen_member = False
    unreadable_member = False
    for name in entries:
        if not name.isdigit():
            continue
        try:
            fields = _stat_fields(int(name))
        except OSError:
            # The entry exists but this process cannot read it. A hidden
            # member may still run in the probed group, so keep the
            # conservative result instead of skipping it.
            unreadable_member = True
            continue
        if fields is None or len(fields) < 3 or fields[2] != target:
            continue
        seen_member = True
        if fields[0] not in _TERMINAL_STATES:
            return True
    # The probe proved that the group exists. A member that this process
    # cannot read may still run, so do not report the group as stopped when
    # a member was unreadable or no member was readable.
    return unreadable_member or not seen_member


def stop_process_group(pgid: int, *, wait_s: float = TERM_GRACE_S) -> bool:
    """Stop every process in a group and report whether the group is gone.

    A caller uses this function before a restart to stop tool descendants that
    outlived their group leader. The function sends ``SIGTERM``, waits up to
    ``wait_s`` seconds, then sends ``SIGKILL``.

    The caller supplies a group ID that it recorded earlier. A process ID can
    be reused after its owner exits, so the caller must make sure that the
    group still belongs to the recorded process before it calls this function.
    This function addresses the group ID alone.

    Args:
        pgid: Positive process-group ID to stop.
        wait_s: Seconds to wait for each member to honour ``SIGTERM``.

    Returns:
        True when no live group member remains. A signal that access denies
        leaves the group unconfirmed, and the function returns False.

    Raises:
        ValueError: If ``pgid`` is not positive.
        OSError: If the operating system reports a signal failure other than
            a missing group or access denial.

    """
    if pgid <= 0:
        msg = "pgid must be positive"
        raise ValueError(msg)
    if not process_group_running(pgid):
        return True
    if not _HAVE_KILLPG:
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        logger.warning("cannot signal process group %s: access denied", pgid)
        return False
    grace_s = max(wait_s, 0.0)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if not process_group_running(pgid):
            return True
        time.sleep(_POLL_S)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        logger.warning("cannot kill process group %s: access denied", pgid)
        return False
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if not process_group_running(pgid):
            return True
        time.sleep(_POLL_S)
    return not process_group_running(pgid)


def begin_shutdown() -> None:
    """Mark the start of teardown and report every later registration.

    A child that starts after this call stays in the live set. Each sweep reads
    that set again, so the final sweep still owns the late child.
    """
    global _shutdown_started
    with _lock:
        _shutdown_started = True


def shutdown_started() -> bool:
    """Return true after :func:`begin_shutdown`."""
    with _lock:
        return _shutdown_started


def _register(pgid: int) -> None:
    """Register one process group for compatibility with direct tests."""
    with _lock:
        late = _shutdown_started
        _live_pgids.add(pgid)
    if late:
        logger.warning("process group %s started during teardown; final sweep owns it", pgid)


def _unregister(pgid: int) -> None:
    """Remove one process group from the registry."""
    with _lock:
        _live_pgids.discard(pgid)


@contextmanager
def track_process_group(pid: int) -> Iterator[None]:
    """Track a child that is the leader of its own process group."""
    if not _HAVE_KILLPG:
        yield
        return
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, OSError):
        yield
        return
    _register(pgid)
    try:
        yield
    finally:
        _unregister(pgid)


def _await_released(pgids: Iterable[int], wait_s: float) -> list[int]:
    """Wait for each owner to release its group and return those still held."""
    remaining = list(pgids)
    deadline = time.monotonic() + wait_s
    while True:
        with _lock:
            remaining = [pgid for pgid in remaining if pgid in _live_pgids]
        if not remaining or time.monotonic() >= deadline:
            return remaining
        time.sleep(_POLL_S)


def _kill(pgids: Iterable[int]) -> list[int]:
    """Send ``SIGKILL`` and release each group that received it."""
    killed: list[int] = []
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGKILL)
            killed.append(pgid)
        except ProcessLookupError:
            # The group already exited, so this SIGKILL had no target.
            pass
        except OSError as exc:  # pragma: no cover - defensive logging
            logger.warning("failed to kill process group %s: %s", pgid, exc)
            continue
        # SIGKILL cannot be ignored or delayed, so ownership can end here.
        _unregister(pgid)
    return killed


def terminate_all(sig: int = signal.SIGTERM, *, wait_s: float = 0.0) -> int:
    """Signal every tracked group and return how many received the signal.

    ``wait_s`` bounds the time spent waiting for the owners to release their
    groups. A group that is still held stays registered, so a later
    :func:`escalate` or :func:`force_kill` still has a target.
    """
    if not _HAVE_KILLPG:
        return 0
    with _lock:
        pgids = sorted(_live_pgids)
    signalled = 0
    for pgid in pgids:
        try:
            os.killpg(pgid, sig)
            signalled += 1
        except ProcessLookupError:
            _unregister(pgid)
        except OSError as exc:  # pragma: no cover - defensive logging
            logger.warning("failed to signal process group %s: %s", pgid, exc)
    if wait_s > 0:
        _await_released(pgids, wait_s)
    if signalled:
        logger.info("signalled %d in-flight subprocess group(s)", signalled)
    return signalled


def escalate(grace_s: float = TERM_GRACE_S) -> tuple[int, ...]:
    """Stop every owned group: ``SIGTERM``, a bounded wait, then ``SIGKILL``.

    Returns the groups that were still held when the grace period ended and
    therefore received ``SIGKILL``. A child that exits on ``SIGTERM`` releases
    its group immediately, so its teardown stays inside the grace period.
    """
    if not _HAVE_KILLPG:
        return ()
    terminate_all(signal.SIGTERM)
    with _lock:
        watched = sorted(_live_pgids)
    if not watched:
        return ()
    survivors = _await_released(watched, grace_s) if grace_s > 0 else watched
    if not survivors:
        return ()
    killed = _kill(survivors)
    if killed:
        logger.warning(
            "killed %d subprocess group(s) that ignored SIGTERM: %s", len(killed), killed
        )
    return tuple(killed)


def force_kill(*, wait_s: float = 0.0) -> tuple[int, ...]:
    """Send ``SIGKILL`` to every tracked group and return the groups it killed.

    A repeated teardown calls this again. The call is safe from a signal
    handler when ``wait_s`` is zero, because it sends signals and does not wait.
    """
    if not _HAVE_KILLPG:
        return ()
    with _lock:
        pgids = sorted(_live_pgids)
    if not pgids:
        return ()
    if wait_s > 0:
        pgids = _await_released(pgids, wait_s)
        if not pgids:
            return ()
    return tuple(_kill(pgids))


def live_count() -> int:
    """Return the number of tracked process groups."""
    with _lock:
        return len(_live_pgids)
