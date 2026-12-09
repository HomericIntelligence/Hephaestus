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
    """Return whether the host supports the required descriptor operations."""
    required_dir_fd = (os.mkdir, os.open, os.stat, os.unlink)
    return (
        os.name == "posix"
        and bool(getattr(os, "O_DIRECTORY", 0))
        and bool(getattr(os, "O_NOFOLLOW", 0))
        and all(operation in os.supports_dir_fd for operation in required_dir_fd)
        and os.stat in os.supports_follow_symlinks
        and os.listdir in os.supports_fd
        and callable(getattr(os, "geteuid", None))
        and fcntl is not None
    )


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


@dataclass(frozen=True)
class EventLogCandidate:
    """Describe one event-log path and its first private directory."""

    path: Path
    private_root: Path


class EventLogHandle:
    """Operate on one event log through a held parent-directory descriptor."""

    def __init__(
        self,
        path: Path,
        directory_descriptor: int,
        *,
        rotate_bytes: int = 0,
        rotate_count: int = 0,
    ) -> None:
        """Bind the display path, a directory descriptor, and rotation limits.

        ``rotate_bytes == 0`` disables size rotation. ``rotate_count`` bounds
        the rotated siblings retained next to the active log. All file
        operations use the bound descriptor, so a renamed parent cannot
        redirect a rename, append, or unlink.
        """
        self.path = path
        self._directory_descriptor = directory_descriptor
        self.rotate_bytes = rotate_bytes
        self.rotate_count = rotate_count
        self._append_count = 0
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
        """Append with size rotation under this log's stable file lock.

        The file descriptor in ``self.path`` carries the process-lifetime
        run lock. This method opens a second descriptor on the same file, so
        ``flock`` coordinates only this append and cannot disturb the run lock.
        A rotation failure is logged and the append continues into the active
        file, so a diagnostic capture failure never stops the pipeline.
        """
        try:
            with self.lock(self.path.name, blocking=True):
                if self._should_rotate():
                    self._rotate_locked()
                # Open after rotation so the descriptor names the active file.
                descriptor = self._open_file(self.path.name, append=True)
                try:
                    self._write_line(descriptor, line)
                finally:
                    os.close(descriptor)
        except OSError as exc:
            LOG.warning(
                "pipeline event-log rotation check failed for %s; appending in place: %s",
                self.path,
                exc,
            )
            descriptor = self._open_file(self.path.name, append=True)
            try:
                self._write_line(descriptor, line)
            finally:
                os.close(descriptor)

    def _should_rotate(self) -> bool:
        """Return whether the next append could exceed the size cap."""
        try:
            size = self.stat_name(self.path.name).st_size
        except FileNotFoundError:
            return False
        return size > 0 and size >= self.rotate_bytes

    def rotate_active(self) -> bool:
        """Rotate the active log now under its lock; return whether it moved.

        The caller holds no file lock. This method takes the same stable lock
        that ``_rotating_append`` uses, so the rename never races an append.
        """
        with self.lock(self.path.name, blocking=True):
            return self._rotate_locked()

    def _rotate_locked(self) -> bool:
        """Rename the active log to a bounded sibling; prune oldest first."""
        try:
            status = self.stat_name(self.path.name)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(status.st_mode):
            return False
        self._append_count += 1
        target = (
            f"{self.path.name}."
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}.{self._append_count}.jsonl"
        )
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

    def rotated_names(self) -> list[str]:
        """Return rotated sibling names for this active log, oldest first.

        Rotation writes a monotonically increasing index, so the index orders
        siblings even when the UTC second is the same.
        """
        prefix = self.path.name + "."
        indexed: list[tuple[int, str]] = []
        for name in self.names():
            if not name.startswith(prefix):
                continue
            match = _ROTATED_SUFFIX.search(name)
            if match is not None:
                indexed.append((int(match.group("index")), name))
        return [name for _index, name in sorted(indexed)]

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
        with self.lock(self.path.name, blocking=True):
            self._prune_rotated()

    def probe_write(self) -> None:
        """Create, write, and remove one private probe in the bound directory."""
        name = f".event-log-probe-{secrets.token_hex(16)}"
        descriptor = self._open_file(name, exclusive=True)
        try:
            os.write(descriptor, b"{}\n")
        finally:
            os.close(descriptor)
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

    @contextmanager
    def lock(self, name: str, *, blocking: bool) -> Iterator[None]:
        """Hold one exclusive advisory lock in the bound directory."""
        descriptor = self._open_file(name)
        try:
            if fcntl is None:  # pragma: no cover - guarded by capability admission
                raise OSError(errno.ENOTSUP, "event-log locking is unavailable")
            operation = fcntl.LOCK_EX
            if not blocking:
                operation |= fcntl.LOCK_NB
            try:
                fcntl.flock(descriptor, operation)
            except OSError as exc:
                if not blocking and exc.errno in {errno.EACCES, errno.EAGAIN}:
                    raise LockUnavailableError(f"Lock already held: {self.path / name}") from exc
                raise
            try:
                yield
            finally:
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
        )
    finally:
        os.close(descriptor)
