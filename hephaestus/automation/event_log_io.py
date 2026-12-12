"""Descriptor-bound file operations for optional pipeline event logs."""

from __future__ import annotations

import errno
import logging
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary

try:
    import fcntl
except ImportError:  # pragma: no cover - unavailable on non-POSIX hosts
    fcntl = None  # type: ignore[assignment]

from hephaestus.utils.file_lock import LockUnavailableError

LOG = logging.getLogger(__name__)

_DIRECTORY_MODE = 0o700
_FILE_MODE = 0o600

# One rotated sibling is named ``<active>.<UTC stamp>-<pid>.<index>.jsonl``.
_ROTATED_SUFFIX = re.compile(
    r"\.(?P<timestamp>\d{8}T\d{6}Z)-(?P<pid>[1-9]\d*)\.(?P<index>\d+)\.jsonl\Z"
)


def event_log_io_supported() -> bool:
    """Return whether the host supports the required descriptor operations.

    This is descriptor-level admission only. A root on a shared filesystem
    uses an exclusive-create claim and needs no advisory lock, so this check
    does not require ``fcntl``. See ``event_log_locking_supported``.
    """
    required_dir_fd = (os.mkdir, os.open, os.rename, os.stat, os.unlink)
    return (
        os.name == "posix"
        and bool(getattr(os, "O_DIRECTORY", 0))
        and bool(getattr(os, "O_NOFOLLOW", 0))
        and all(operation in os.supports_dir_fd for operation in required_dir_fd)
        and os.stat in os.supports_follow_symlinks
        and os.listdir in os.supports_fd
        and callable(getattr(os, "ftruncate", None))
        and callable(getattr(os, "geteuid", None))
    )


def event_log_locking_supported() -> bool:
    """Return whether the host can take an advisory ``flock``.

    Only a node-local root uses the flock posture. A shared root claims a run
    with an exclusive create and never takes a lock.
    """
    return event_log_io_supported() and fcntl is not None


def _effective_uid() -> int:
    """Return the effective user identifier after capability admission."""
    get_effective_uid = getattr(os, "geteuid", None)
    if not callable(get_effective_uid):
        raise OSError(errno.ENOTSUP, "effective user identifiers are unavailable")
    return int(get_effective_uid())


def _directory_flags() -> int:
    """Return the admitted flags for a no-follow directory open."""
    if not event_log_io_supported():
        raise OSError(errno.ENOTSUP, "descriptor-bound event logs are unavailable")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _validate_private_directory(descriptor: int) -> None:
    """Require one private directory owned by the effective user."""
    status = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(status.st_mode)
        or stat.S_IMODE(status.st_mode) != _DIRECTORY_MODE
        or status.st_uid != _effective_uid()
    ):
        raise OSError(errno.EPERM, "event-log directory is not private")


class _StableLockState:
    """Share one run lock and serialize its short append transactions."""

    def __init__(self) -> None:
        self.run_mutex = Lock()
        self.append_mutex = Lock()
        self.run_active = False


_STABLE_LOCK_STATES: WeakValueDictionary[str, _StableLockState] = WeakValueDictionary()
_STABLE_LOCK_STATES_GUARD = Lock()


@dataclass(frozen=True)
class EventLogCandidate:
    """Describe one event-log path and its first private directory.

    ``exclusive_claim`` selects the run-claim posture. The default ``False``
    keeps the node-local flock posture. A shared root sets it to ``True`` and
    claims the run with an exclusive create instead of an advisory lock.
    """

    path: Path
    private_root: Path
    exclusive_claim: bool = False


class EventLogHandle:
    """Operate on one event log through a held parent-directory descriptor."""

    def __init__(
        self,
        path: Path,
        directory_descriptor: int,
        *,
        rotate_bytes: int = 0,
        rotate_count: int = 0,
        exclusive_claim: bool = False,
    ) -> None:
        """Bind the display path, a directory descriptor, and rotation limits.

        ``rotate_bytes == 0`` disables size rotation. ``rotate_count`` bounds
        the rotated siblings retained next to the active log. All file
        operations use the bound descriptor, so a renamed parent cannot
        redirect a rename, append, or unlink. ``exclusive_claim`` selects the
        shared-root claim posture, which never takes an advisory lock.
        """
        self.path = path
        self._directory_descriptor = directory_descriptor
        self.rotate_bytes = rotate_bytes
        self.rotate_count = rotate_count
        self.exclusive_claim = exclusive_claim
        self._stable_lock_name = f".{path.name}.lock"
        lock_key = os.fspath(_absolute_path(path).parent / self._stable_lock_name)
        with _STABLE_LOCK_STATES_GUARD:
            lock_state = _STABLE_LOCK_STATES.get(lock_key)
            if lock_state is None:
                lock_state = _StableLockState()
                _STABLE_LOCK_STATES[lock_key] = lock_state
        self._stable_lock_state = lock_state
        # The retention lifecycle sets this only after explicit clean-exit
        # deletion, so final pruning cannot recreate the active file.
        self.active_deleted = False

    def _open_file(
        self,
        name: str,
        *,
        append: bool = False,
        exclusive: bool = False,
    ) -> int:
        """Open one private regular file relative to the bound directory."""
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        if exclusive:
            flags |= os.O_EXCL
        if append:
            flags |= os.O_APPEND
        descriptor = os.open(
            name,
            flags,
            _FILE_MODE,
            dir_fd=self._directory_descriptor,
        )
        try:
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode) or status.st_uid != _effective_uid():
                raise OSError(errno.EPERM, "event-log file is not private")
            os.fchmod(descriptor, _FILE_MODE)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    def append_line(self, line: str) -> None:
        """Append one complete UTF-8 line to the bound event log.

        When a size cap is set, a rotation check runs under the bound-directory
        file lock before each append. The append, its rotation check, and any
        rename share that lock, so a concurrent writer cannot split one line
        across the active file and a rotated sibling.
        """
        if self.rotate_bytes > 0:
            self._rotating_append(line)
            return
        descriptor = self._open_file(self.path.name, append=True)
        try:
            self._write_line(descriptor, line)
        finally:
            os.close(descriptor)

    @staticmethod
    def _write_line(descriptor: int, line: str) -> None:
        """Write one complete UTF-8 line to an open descriptor."""
        data = line.encode("utf-8")
        while data:
            written = os.write(descriptor, data)
            if written == 0:
                raise OSError(errno.EIO, "event-log append did not make progress")
            data = data[written:]

    def _rotating_append(self, line: str) -> None:
        """Append with size rotation under the stable run-lock sidecar.

        The sidecar inode survives active-file renames. A rotation failure is
        logged and the append continues under the same lock. A write failure
        rolls the active file back to its original size and propagates; it is
        never retried as a duplicate append outside the lock.
        """
        with self._append_lock():
            try:
                if self._should_rotate():
                    self._rotate_locked()
            except OSError as exc:
                LOG.warning(
                    "pipeline event-log rotation check failed for %s; appending in place: %s",
                    self.path,
                    exc,
                )
            # Open after rotation so the descriptor names the active file.
            descriptor = self._open_file(self.path.name, append=True)
            try:
                original_size = os.fstat(descriptor).st_size
                try:
                    self._write_line(descriptor, line)
                except OSError:
                    try:
                        os.ftruncate(descriptor, original_size)
                    except OSError as rollback_error:
                        LOG.warning(
                            "pipeline event-log append rollback failed for %s: %s",
                            self.path,
                            rollback_error,
                        )
                    raise
            finally:
                os.close(descriptor)

    def _should_rotate(self) -> bool:
        """Return whether the next append could exceed the size cap."""
        try:
            size = self.stat_name(self.path.name).st_size
        except FileNotFoundError:
            return False
        return size > 0 and size >= self.rotate_bytes

    def _rotate_locked(self) -> bool:
        """Rename the active log to a bounded sibling; prune oldest first."""
        try:
            status = self.stat_name(self.path.name)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(status.st_mode):
            return False
        target = self._next_rotation_name()
        os.rename(
            self.path.name,
            target,
            src_dir_fd=self._directory_descriptor,
            dst_dir_fd=self._directory_descriptor,
        )
        LOG.info("rotated pipeline event log %s to %s", self.path, target)
        # Prune after the rename so the retained count is exact.
        self._prune_rotated()
        return True

    def _next_rotation_name(self) -> str:
        """Return an unused sibling name with the next directory-wide index."""
        next_index = max((index for index, _name in self._rotated_siblings()), default=0) + 1
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        while True:
            target = f"{self.path.name}.{timestamp}-{os.getpid()}.{next_index}.jsonl"
            try:
                self.stat_name(target)
            except FileNotFoundError:
                return target
            next_index += 1

    def _rotated_siblings(self) -> list[tuple[int, str]]:
        """Return indexed rotated siblings, oldest first."""
        prefix = self.path.name + "."
        indexed: list[tuple[int, str]] = []
        for name in self.names():
            if not name.startswith(prefix):
                continue
            match = _ROTATED_SUFFIX.search(name)
            if match is not None:
                indexed.append((int(match.group("index")), name))
        return sorted(indexed)

    def rotated_names(self) -> list[str]:
        """Return rotated sibling names for this active log, oldest first.

        Rotation derives a monotonically increasing index from existing
        siblings, so transient handles cannot reuse an index in one UTC second.
        """
        return [name for _index, name in self._rotated_siblings()]

    def _prune_rotated(self, keep: int | None = None) -> None:
        """Unlink the oldest rotated siblings beyond the retained count."""
        limit = self.rotate_count if keep is None else keep
        names = self.rotated_names()
        for name in names[: max(0, len(names) - limit)]:
            try:
                self.unlink_name(name)
                LOG.info("removed rotated pipeline event log %s", self.path.parent / name)
            except OSError as exc:
                LOG.warning(
                    "pipeline event-log rotated-log cleanup failed for %s: %s",
                    self.path.parent / name,
                    exc,
                )

    def prune_rotated(self) -> None:
        """Prune rotated siblings to the retained count under the log lock."""
        with self._append_lock():
            # Clean exit historically creates the active file even when the run
            # emitted no records. Keep that contract without locking its inode.
            descriptor = self._open_file(self.path.name, append=True)
            os.close(descriptor)
            self._prune_rotated()

    def probe_write(self) -> None:
        """Verify a private write and a real directory-relative rename."""
        source = f".event-log-probe-{secrets.token_hex(16)}"
        target = f".event-log-probe-{secrets.token_hex(16)}"
        try:
            descriptor = self._open_file(source, exclusive=True)
            try:
                self._write_line(descriptor, "{}\n")
            finally:
                os.close(descriptor)
            os.rename(
                source,
                target,
                src_dir_fd=self._directory_descriptor,
                dst_dir_fd=self._directory_descriptor,
            )
            try:
                self.stat_name(source)
            except FileNotFoundError:
                pass
            else:
                raise OSError(errno.ENOTSUP, "event-log rename left its source in place")
            status = self.stat_name(target)
            if not stat.S_ISREG(status.st_mode) or status.st_uid != _effective_uid():
                raise OSError(errno.EPERM, "event-log rename did not preserve the private file")
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(target, flags, dir_fd=self._directory_descriptor)
            try:
                if os.read(descriptor, 4) != b"{}\n":
                    raise OSError(errno.EIO, "event-log rename changed the probe content")
            finally:
                os.close(descriptor)
        finally:
            for name in (source, target):
                with suppress(OSError):
                    os.unlink(name, dir_fd=self._directory_descriptor)

    def names(self) -> list[str]:
        """Return names from the bound directory."""
        return os.listdir(self._directory_descriptor)

    def stat_name(self, name: str) -> os.stat_result:
        """Return no-follow metadata for one bound child name."""
        return os.stat(
            name,
            dir_fd=self._directory_descriptor,
            follow_symlinks=False,
        )

    def unlink_name(self, name: str) -> None:
        """Remove one child from the bound directory."""
        os.unlink(name, dir_fd=self._directory_descriptor)

    def _flock(self, descriptor: int, name: str, *, blocking: bool) -> None:
        """Acquire one advisory lock on an open descriptor."""
        if fcntl is None:  # pragma: no cover - guarded by capability admission
            raise OSError(errno.ENOTSUP, "event-log locking is unavailable")
        operation = fcntl.LOCK_EX
        if not blocking:
            operation |= fcntl.LOCK_NB
        try:
            fcntl.flock(descriptor, operation)
        except OSError as exc:
            if not blocking and exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise LockUnavailableError(f"Lock already held: {self.path.parent / name}") from exc
            raise

    @contextmanager
    def _append_lock(self) -> Iterator[None]:
        """Serialize one append without holding a thread lock for the whole run."""
        state = self._stable_lock_state
        if self.exclusive_claim:
            # A shared root takes no advisory lock. The exclusive-create run
            # claim already excludes other processes; this mutex serializes
            # threads in this process.
            with state.append_mutex:
                yield
            return
        descriptor: int | None = None
        with state.append_mutex:
            if not state.run_active:
                descriptor = self._open_file(self._stable_lock_name)
                try:
                    self._flock(descriptor, self._stable_lock_name, blocking=True)
                except BaseException:
                    os.close(descriptor)
                    raise
            try:
                yield
            finally:
                if descriptor is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                    finally:
                        os.close(descriptor)

    def _claim_exclusive(self, name: str) -> None:
        """Claim one name with an exclusive create and keep the inode.

        The created file is the cross-process claim. The lifecycle unlinks a
        per-run claim on clean exit; a crash leaves it for the pid-liveness
        reclaim sweep.
        """
        try:
            descriptor = self._open_file(name, exclusive=True)
        except FileExistsError as exc:
            raise LockUnavailableError(f"Lock already held: {self.path.parent / name}") from exc
        os.close(descriptor)

    @contextmanager
    def _stable_lock(self, *, blocking: bool) -> Iterator[None]:
        """Own the run sidecar while allowing short appends on other threads."""
        state = self._stable_lock_state
        acquired = state.run_mutex.acquire(blocking=blocking)
        if not acquired:
            raise LockUnavailableError(
                f"Lock already held: {self.path.parent / self._stable_lock_name}"
            )
        descriptor: int | None = None
        try:
            acquired_append = state.append_mutex.acquire(blocking=blocking)
            if not acquired_append:
                raise LockUnavailableError(
                    f"Lock already held: {self.path.parent / self._stable_lock_name}"
                )
            try:
                descriptor = self._open_file(self._stable_lock_name)
                try:
                    self._flock(descriptor, self._stable_lock_name, blocking=blocking)
                except BaseException:
                    os.close(descriptor)
                    raise
                state.run_active = True
            finally:
                state.append_mutex.release()
            try:
                yield
            finally:
                with state.append_mutex:
                    state.run_active = False
                    try:
                        if fcntl is not None:
                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                    finally:
                        os.close(descriptor)
        finally:
            state.run_mutex.release()

    @contextmanager
    def lock(self, name: str, *, blocking: bool) -> Iterator[None]:
        """Hold an exclusive claim or advisory lock in the bound directory."""
        if self.exclusive_claim:
            self._claim_exclusive(name)
            yield
            return
        if name == self._stable_lock_name:
            with self._stable_lock(blocking=blocking):
                yield
            return
        descriptor = self._open_file(name)
        try:
            self._flock(descriptor, name, blocking=blocking)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _absolute_path(path: Path) -> Path:
    """Return one lexical absolute path without following a symlink."""
    return Path(os.path.abspath(os.fspath(path)))


@contextmanager
def open_event_log_handle(
    candidate: EventLogCandidate,
    *,
    rotate_bytes: int = 0,
    rotate_count: int = 0,
) -> Iterator[EventLogHandle]:
    """Create and bind one event-log directory without following components.

    ``rotate_bytes`` and ``rotate_count`` bound the active log size and the
    retained rotated siblings. The default zero values disable rotation.
    """
    if not event_log_io_supported():
        raise OSError(errno.ENOTSUP, "descriptor-bound event logs are unavailable")
    path = _absolute_path(candidate.path)
    parent = path.parent
    private_root = _absolute_path(candidate.private_root)
    try:
        parent.relative_to(private_root)
    except ValueError as exc:
        raise OSError(errno.EPERM, "event-log path is outside its private root") from exc

    descriptor = os.open(parent.anchor, _directory_flags())
    current_path = Path(parent.anchor)
    try:
        for component in parent.parts[1:]:
            if component in {"", ".", ".."}:
                raise OSError(errno.EPERM, "event-log path has an unsafe component")
            child_path = current_path / component
            created = False
            try:
                child_descriptor = os.open(
                    component,
                    _directory_flags(),
                    dir_fd=descriptor,
                )
            except FileNotFoundError:
                with suppress(FileExistsError):
                    os.mkdir(component, _DIRECTORY_MODE, dir_fd=descriptor)
                    created = True
                child_descriptor = os.open(
                    component,
                    _directory_flags(),
                    dir_fd=descriptor,
                )
            if created or child_path == private_root or private_root in child_path.parents:
                try:
                    _validate_private_directory(child_descriptor)
                except BaseException:
                    os.close(child_descriptor)
                    raise
            os.close(descriptor)
            descriptor = child_descriptor
            current_path = child_path
        yield EventLogHandle(
            path,
            descriptor,
            rotate_bytes=rotate_bytes,
            rotate_count=rotate_count,
            exclusive_claim=candidate.exclusive_claim,
        )
    finally:
        os.close(descriptor)
