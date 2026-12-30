"""Scoped ownership and cleanup for service-created temporary paths.

A scope creates temporary files and directories and binds each one to the
parent directory descriptor, name, and inode identity observed at creation.
Owned paths clean up in reverse creation order. Cleanup removes a path only
when its identity still matches. A replaced, linked, or foreign path is
preserved and reported.

Callers can use :meth:`OwnedFileScope.chmod` to set final permissions after a
write. :meth:`OwnedFileScope.publish` and :meth:`OwnedFileScope.retain` hand
off an owned path and remove it from automatic cleanup. Agent-created workspace
files do not belong in this scope.
"""

from __future__ import annotations

import os
import secrets
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Literal

_PARENT_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
_CHILD_DIRECTORY_FLAGS = _PARENT_FLAGS | getattr(os, "O_NOFOLLOW", 0)
_CREATE_FILE_FLAGS = (
    os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_CREATE_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_MAX_NAME_ATTEMPTS = 128
_OPEN_MODES = frozenset({"r", "rb", "w", "wb", "a", "ab", "r+", "r+b", "w+", "w+b", "a+", "a+b"})


class OwnedFileError(RuntimeError):
    """Report an ownership operation that cannot proceed safely."""


@dataclass(frozen=True)
class RetainedPath:
    """Record one path that cleanup did not remove."""

    path: Path
    reason: str


class OwnedFileCleanupError(RuntimeError):
    """Report retained paths after cleanup of a successful scope."""

    def __init__(self, retained: Sequence[RetainedPath]) -> None:
        """Store the retained paths and build a diagnostic message."""
        self.retained = tuple(retained)
        details = "; ".join(f"{item.path}: {item.reason}" for item in self.retained)
        super().__init__(f"owned file cleanup retained {len(self.retained)} path(s): {details}")


@dataclass
class _Record:
    """Hold one path binding that the scope created."""

    path: Path
    parent_fd: int
    name: str
    identity: tuple[int, int, int, int]
    kind: Literal["file", "directory"]
    state: Literal["active", "published", "retained", "closed"] = "active"
    handles: list[IO[Any]] = field(default_factory=list)


@dataclass
class _TreeFrame:
    """Hold one directory level during iterative tree cleanup."""

    descriptor: int
    path: Path
    names: list[str]
    index: int = 0
    close_descriptor: bool = True
    parent_descriptor: int | None = None
    parent_name: str = ""
    expected_node: tuple[int, int] | None = None


def _entry_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    """Return stable ownership fields that do not change when a file is written."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        stat.S_IFMT(metadata.st_mode),
        metadata.st_uid,
    )


def _absolute_path(path: str | os.PathLike[str]) -> Path:
    """Return an absolute normalized path for scope lookup and reporting."""
    return Path(os.path.abspath(os.fspath(path)))


def _validate_name_part(value: str, parameter: str) -> None:
    """Reject name parts that can escape the bound parent directory."""
    separators = {os.sep}
    if os.altsep:
        separators.add(os.altsep)
    if "\0" in value or any(separator in value for separator in separators):
        raise ValueError(f"{parameter} must not contain path separators or NUL")


def _parent_path(directory: str | os.PathLike[str] | None) -> Path:
    """Return the absolute parent directory used to create a resource."""
    base = tempfile.gettempdir() if directory is None else directory
    return _absolute_path(base)


def _ownership_problem(
    record: _Record,
    metadata: os.stat_result,
    *,
    require_single_link: bool,
) -> str | None:
    """Return a preservation reason when metadata no longer matches ownership."""
    if stat.S_ISLNK(metadata.st_mode):
        return "path was replaced by a symbolic link"
    if _entry_identity(metadata) != record.identity:
        if stat.S_IFMT(metadata.st_mode) != record.identity[2]:
            return "path type changed"
        return "path identity changed"
    if record.kind == "file" and require_single_link and metadata.st_nlink != 1:
        return "path has multiple hard links"
    return None


def _lstat_entry(record: _Record) -> os.stat_result | None:
    """Return entry metadata relative to the bound parent, or None if absent."""
    try:
        return os.stat(record.name, dir_fd=record.parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _close_handles(record: _Record) -> list[str]:
    """Close handles that callers opened through the scope."""
    problems: list[str] = []
    for handle in record.handles:
        if handle.closed:
            continue
        try:
            handle.close()
        except Exception as exc:
            problems.append(f"could not close open handle: {exc}")
    record.handles.clear()
    return problems


def _close_parent_descriptor(record: _Record) -> list[str]:
    """Close the bound parent descriptor and release its reference."""
    if record.parent_fd < 0:
        return []
    descriptor = record.parent_fd
    record.parent_fd = -1
    try:
        os.close(descriptor)
    except OSError as exc:
        return [f"could not close parent descriptor: {exc}"]
    return []


def _cleanup_file(record: _Record) -> list[RetainedPath]:
    """Remove one owned file only when its identity and link count match."""
    try:
        metadata = _lstat_entry(record)
    except OSError as exc:
        return [RetainedPath(record.path, str(exc))]
    if metadata is None:
        return []
    problem = _ownership_problem(record, metadata, require_single_link=True)
    if problem is not None:
        return [RetainedPath(record.path, problem)]
    try:
        os.unlink(record.name, dir_fd=record.parent_fd)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [RetainedPath(record.path, str(exc))]
    return []


def _descend_tree_directory(
    parent_fd: int,
    name: str,
    child_path: Path,
    metadata: os.stat_result,
) -> tuple[_TreeFrame | None, RetainedPath | None]:
    """Open one child directory and list its entries for cleanup."""
    try:
        child_fd = os.open(name, _CHILD_DIRECTORY_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, RetainedPath(child_path, str(exc))
    frame: _TreeFrame | None = None
    try:
        opened = os.fstat(child_fd)
        if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
            return None, RetainedPath(child_path, "directory identity changed")
        child_names = os.listdir(child_fd)
        frame = _TreeFrame(
            child_fd,
            child_path,
            child_names,
            parent_descriptor=parent_fd,
            parent_name=name,
            expected_node=(metadata.st_dev, metadata.st_ino),
        )
        return frame, None
    except OSError as exc:
        return None, RetainedPath(child_path, str(exc))
    finally:
        if frame is None:
            os.close(child_fd)


def _remove_tree_entry(
    frame: _TreeFrame,
    name: str,
) -> tuple[_TreeFrame | None, RetainedPath | None]:
    """Remove one child entry or return a child frame for directory descent."""
    child_path = frame.path / name
    try:
        metadata = os.stat(name, dir_fd=frame.descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, RetainedPath(child_path, str(exc))
    if stat.S_ISDIR(metadata.st_mode):
        return _descend_tree_directory(
            frame.descriptor,
            name,
            child_path,
            metadata,
        )
    try:
        os.unlink(name, dir_fd=frame.descriptor)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return None, RetainedPath(child_path, str(exc))
    return None, None


def _finish_tree_frame(frame: _TreeFrame) -> list[RetainedPath]:
    """Close one completed tree frame and remove its parent directory entry."""
    failures: list[RetainedPath] = []
    if frame.close_descriptor:
        try:
            os.close(frame.descriptor)
        except OSError as exc:
            failures.append(
                RetainedPath(
                    frame.path,
                    f"could not close directory descriptor: {exc}",
                )
            )
    if frame.parent_descriptor is None or frame.expected_node is None:
        return failures
    try:
        current = os.stat(
            frame.parent_name,
            dir_fd=frame.parent_descriptor,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return failures
    except OSError as exc:
        failures.append(RetainedPath(frame.path, str(exc)))
        return failures
    if (current.st_dev, current.st_ino) != frame.expected_node:
        failures.append(RetainedPath(frame.path, "directory identity changed before removal"))
        return failures
    try:
        os.rmdir(frame.parent_name, dir_fd=frame.parent_descriptor)
    except FileNotFoundError:
        pass
    except OSError as exc:
        failures.append(RetainedPath(frame.path, str(exc)))
    return failures


def _remove_tree_contents(
    root_fd: int,
    root_path: Path,
    names: list[str],
) -> list[RetainedPath]:
    """Remove children through held no-follow descriptors without recursion."""
    failures: list[RetainedPath] = []
    stack = [_TreeFrame(root_fd, root_path, names, close_descriptor=False)]
    while stack:
        frame = stack[-1]
        if frame.index < len(frame.names):
            name = frame.names[frame.index]
            frame.index += 1
            child, failure = _remove_tree_entry(frame, name)
            if failure is not None:
                failures.append(failure)
            if child is not None:
                stack.append(child)
            continue
        stack.pop()
        failures.extend(_finish_tree_frame(frame))
    return failures


def _open_owned_directory(
    record: _Record,
) -> tuple[int | None, list[RetainedPath]]:
    """Open an owned directory root and verify it still matches its record."""
    try:
        metadata = _lstat_entry(record)
    except OSError as exc:
        return None, [RetainedPath(record.path, str(exc))]
    if metadata is None:
        return None, []
    problem = _ownership_problem(record, metadata, require_single_link=False)
    if problem is not None:
        return None, [RetainedPath(record.path, problem)]
    try:
        root_fd = os.open(
            record.name,
            _CHILD_DIRECTORY_FLAGS,
            dir_fd=record.parent_fd,
        )
    except FileNotFoundError:
        return None, []
    except OSError as exc:
        return None, [RetainedPath(record.path, str(exc))]
    problem = _ownership_problem(record, os.fstat(root_fd), require_single_link=False)
    if problem is not None:
        os.close(root_fd)
        return None, [RetainedPath(record.path, problem)]
    return root_fd, []


def _remove_directory_root(record: _Record) -> list[RetainedPath]:
    """Verify the directory root again and remove its empty parent entry."""
    try:
        current = _lstat_entry(record)
    except OSError as exc:
        return [RetainedPath(record.path, str(exc))]
    if current is None:
        return []
    problem = _ownership_problem(record, current, require_single_link=False)
    if problem is not None:
        return [RetainedPath(record.path, f"directory changed before removal: {problem}")]
    try:
        os.rmdir(record.name, dir_fd=record.parent_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return [RetainedPath(record.path, str(exc))]
    return []


def _cleanup_directory(record: _Record) -> list[RetainedPath]:
    """Remove an owned private directory tree and preserve a replacement root."""
    root_fd, failures = _open_owned_directory(record)
    if root_fd is None:
        return failures
    try:
        try:
            names = os.listdir(root_fd)
        except OSError as exc:
            failures.append(RetainedPath(record.path, str(exc)))
        else:
            failures.extend(_remove_tree_contents(root_fd, record.path, names))
    finally:
        os.close(root_fd)
    failures.extend(_remove_directory_root(record))
    return failures


def _cleanup_record(
    record: _Record,
    *,
    preserve_reason: str | None = None,
    report_preservation: bool = True,
) -> list[RetainedPath]:
    """Close handles, remove one owned path, and release its descriptors."""
    failures: list[RetainedPath] = []
    handle_problems = _close_handles(record)
    if handle_problems:
        failures.append(RetainedPath(record.path, "; ".join(handle_problems)))
    if preserve_reason is not None:
        if report_preservation:
            failures.append(RetainedPath(record.path, preserve_reason))
    elif not handle_problems:
        try:
            if record.kind == "file":
                failures.extend(_cleanup_file(record))
            else:
                failures.extend(_cleanup_directory(record))
        except Exception as exc:
            failures.append(RetainedPath(record.path, f"cleanup failed: {exc}"))
    for problem in _close_parent_descriptor(record):
        failures.append(RetainedPath(record.path, problem))
    record.state = "closed"
    return failures


def _open_flags(mode: str) -> tuple[int, bool]:
    """Validate an open mode and return descriptor flags plus binary status."""
    if mode not in _OPEN_MODES:
        raise ValueError(f"unsupported mode: {mode!r}")
    binary = "b" in mode
    if "+" in mode:
        access = os.O_RDWR
    elif mode[0] in {"w", "a"}:
        access = os.O_WRONLY
    else:
        access = os.O_RDONLY
    flags = access | _CREATE_FLAGS
    if mode[0] == "a":
        flags |= os.O_APPEND
    return flags, binary


def _verify_owned_file(
    record: _Record,
    *,
    require_single_link: bool,
    action: str,
) -> None:
    """Raise when an owned file path no longer matches its creation identity."""
    try:
        metadata = _lstat_entry(record)
    except OSError as exc:
        raise OwnedFileError(f"could not verify ownership of {record.path}: {exc}") from exc
    if metadata is None:
        raise OwnedFileError(f"owned file is missing: {record.path}")
    problem = _ownership_problem(
        record,
        metadata,
        require_single_link=require_single_link,
    )
    if problem is not None:
        raise OwnedFileError(f"refusing to {action} {record.path}: {problem}")


def _prepare_open_descriptor(descriptor: int, mode: str) -> None:
    """Apply truncation or append positioning after identity verification."""
    if mode[0] == "w":
        os.ftruncate(descriptor, 0)
        os.lseek(descriptor, 0, os.SEEK_SET)
    elif mode[0] == "a":
        os.lseek(descriptor, 0, os.SEEK_END)


def _wrap_open_descriptor(
    descriptor: int,
    mode: str,
    binary: bool,
    encoding: str | None,
) -> IO[Any]:
    """Wrap a verified descriptor as a text or binary file object."""
    if binary:
        return os.fdopen(descriptor, mode)
    return os.fdopen(descriptor, mode, encoding=encoding)


class OwnedFileScope:
    """Create temporary paths and remove only the resources that remain owned."""

    def __init__(self) -> None:
        """Start an empty scope with no shared registry."""
        self._records: list[_Record] = []
        self._by_path: dict[Path, _Record] = {}
        self._closed = False
        self._entered = False

    def __enter__(self) -> OwnedFileScope:
        """Enter one context-managed lifetime."""
        if self._closed:
            raise OwnedFileError("owned file scope is closed")
        if self._entered:
            raise OwnedFileError("owned file scope is already active")
        self._entered = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> Literal[False]:
        """Clean up active paths and preserve the primary exception."""
        failures = self._finish(exc_value)
        if exc_type is None and failures:
            raise OwnedFileCleanupError(failures)
        return False

    def close(self) -> None:
        """Clean up active paths and raise a cleanup error when paths remain."""
        failures = self._finish(None)
        if failures:
            raise OwnedFileCleanupError(failures)

    def _ensure_open(self) -> None:
        """Reject operations after the scope lifetime ends."""
        if self._closed:
            raise OwnedFileError("owned file scope is closed")

    def _finish(self, primary: BaseException | None) -> list[RetainedPath]:
        """Clean up each active record and attach notes to a primary error."""
        failures: list[RetainedPath] = []
        if not self._closed:
            try:
                retained_paths = [
                    record.path for record in self._records if record.state == "retained"
                ]
                failed_paths: list[Path] = []
                for record in reversed(self._records):
                    if record.state != "active":
                        continue
                    preserve_reason = None
                    report_preservation = False
                    if record.kind == "directory":
                        contains_retained = any(
                            record.path == path or record.path in path.parents
                            for path in retained_paths
                        )
                        contains_failed = any(
                            record.path == path or record.path in path.parents
                            for path in failed_paths
                        )
                        if contains_failed:
                            preserve_reason = "directory contains unremoved owned paths"
                            report_preservation = True
                        elif contains_retained:
                            preserve_reason = "directory contains retained owned paths"
                    record_failures = _cleanup_record(
                        record,
                        preserve_reason=preserve_reason,
                        report_preservation=report_preservation,
                    )
                    failures.extend(record_failures)
                    if preserve_reason is not None:
                        retained_paths.append(record.path)
                    if record_failures:
                        failed_paths.append(record.path)
            finally:
                self._closed = True
                self._records.clear()
                self._by_path.clear()
        if primary is not None:
            for failure in failures:
                primary.add_note(
                    f"Owned file cleanup is incomplete for {failure.path}: {failure.reason}"
                )
            return []
        return failures

    def _require_active(self, path: str | os.PathLike[str]) -> _Record:
        """Return the active record for a path created by this scope."""
        self._ensure_open()
        key = _absolute_path(path)
        record = self._by_path.get(key)
        if record is None:
            raise OwnedFileError(f"path is not owned by this scope: {key}")
        if record.state != "active":
            raise OwnedFileError(f"path is no longer active in this scope: {key}")
        return record

    def _require_active_file(self, path: str | os.PathLike[str]) -> _Record:
        """Return an active record only when it names an owned file."""
        record = self._require_active(path)
        if record.kind != "file":
            raise OwnedFileError(f"path is not an owned file: {record.path}")
        return record

    def _new_parent(self, directory: str | os.PathLike[str] | None) -> tuple[Path, int]:
        """Open the parent directory descriptor used for resource creation."""
        parent = _parent_path(directory)
        return parent, os.open(parent, _PARENT_FLAGS)

    def temp_file(
        self,
        *,
        dir: str | os.PathLike[str] | None = None,
        prefix: str = "tmp-",
        suffix: str = "",
    ) -> Path:
        """Create a private 0o600 temporary file and register it for cleanup."""
        self._ensure_open()
        _validate_name_part(prefix, "prefix")
        _validate_name_part(suffix, "suffix")
        parent, parent_fd = self._new_parent(dir)
        try:
            for _ in range(_MAX_NAME_ATTEMPTS):
                name = f"{prefix}{secrets.token_hex(8)}{suffix}"
                try:
                    descriptor = os.open(
                        name,
                        _CREATE_FILE_FLAGS,
                        0o600,
                        dir_fd=parent_fd,
                    )
                except FileExistsError:
                    continue
                try:
                    os.fchmod(descriptor, 0o600)
                    metadata = os.fstat(descriptor)
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
                        raise OSError("created temporary path is not an owned regular file")
                    identity = _entry_identity(metadata)
                except BaseException as failure:
                    os.close(descriptor)
                    try:
                        os.unlink(name, dir_fd=parent_fd)
                    except OSError as cleanup:
                        failure.add_note(f"Owned file creation cleanup is incomplete: {cleanup}")
                    raise
                os.close(descriptor)
                record = _Record(
                    path=parent / name,
                    parent_fd=parent_fd,
                    name=name,
                    identity=identity,
                    kind="file",
                )
                self._records.append(record)
                self._by_path[record.path] = record
                return record.path
            raise FileExistsError("could not create a unique temporary file name")
        except BaseException:
            os.close(parent_fd)
            raise

    def temp_dir(
        self,
        *,
        dir: str | os.PathLike[str] | None = None,
        prefix: str = "tmp-",
    ) -> Path:
        """Create a private temporary directory and register it for cleanup."""
        self._ensure_open()
        _validate_name_part(prefix, "prefix")
        parent, parent_fd = self._new_parent(dir)
        try:
            for _ in range(_MAX_NAME_ATTEMPTS):
                name = f"{prefix}{secrets.token_hex(8)}"
                try:
                    os.mkdir(name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    continue
                descriptor = -1
                try:
                    descriptor = os.open(
                        name,
                        _CHILD_DIRECTORY_FLAGS,
                        dir_fd=parent_fd,
                    )
                    metadata = os.fstat(descriptor)
                    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
                        raise OSError("created temporary path is not an owned directory")
                    os.fchmod(descriptor, 0o700)
                    identity = _entry_identity(os.fstat(descriptor))
                except BaseException as failure:
                    if descriptor >= 0:
                        os.close(descriptor)
                    try:
                        os.rmdir(name, dir_fd=parent_fd)
                    except OSError as cleanup:
                        failure.add_note(
                            f"Owned directory creation cleanup is incomplete: {cleanup}"
                        )
                    raise
                os.close(descriptor)
                record = _Record(
                    path=parent / name,
                    parent_fd=parent_fd,
                    name=name,
                    identity=identity,
                    kind="directory",
                )
                self._records.append(record)
                self._by_path[record.path] = record
                return record.path
            raise FileExistsError("could not create a unique temporary directory name")
        except BaseException:
            os.close(parent_fd)
            raise

    def open(
        self,
        path: str | os.PathLike[str],
        mode: str = "r+b",
        *,
        encoding: str | None = None,
    ) -> IO[Any]:
        """Open an owned file after verifying that its identity still matches."""
        flags, binary = _open_flags(mode)
        if binary and encoding is not None:
            raise ValueError("encoding is only valid in text mode")
        record = self._require_active_file(path)
        _verify_owned_file(record, require_single_link=False, action="open")
        descriptor = os.open(record.name, flags, dir_fd=record.parent_fd)
        try:
            opened = os.fstat(descriptor)
            problem = _ownership_problem(record, opened, require_single_link=False)
            if problem is not None:
                raise OwnedFileError(f"refusing to open {record.path}: {problem}")
            _prepare_open_descriptor(descriptor, mode)
            handle = _wrap_open_descriptor(descriptor, mode, binary, encoding)
        except BaseException:
            os.close(descriptor)
            raise
        record.handles.append(handle)
        return handle

    def chmod(
        self,
        path: str | os.PathLike[str],
        permissions: int,
    ) -> None:
        """Apply final permissions to an owned file after verifying its identity."""
        self._ensure_open()
        if permissions < 0 or permissions > 0o777:
            raise ValueError("permissions must be between 0o000 and 0o777")
        record = self._require_active_file(path)
        handle_problems = _close_handles(record)
        if handle_problems:
            raise OwnedFileError(
                f"could not close open handle before chmod: {'; '.join(handle_problems)}"
            )
        _verify_owned_file(record, require_single_link=True, action="chmod")
        descriptor = os.open(
            record.name,
            os.O_RDONLY | _CREATE_FLAGS,
            dir_fd=record.parent_fd,
        )
        try:
            opened = os.fstat(descriptor)
            problem = _ownership_problem(record, opened, require_single_link=True)
            if problem is not None:
                raise OwnedFileError(f"refusing to chmod {record.path}: {problem}")
            os.fchmod(descriptor, permissions)
        finally:
            os.close(descriptor)

    def publish(
        self,
        source: str | os.PathLike[str],
        destination: str | os.PathLike[str],
    ) -> Path:
        """Atomically move an owned file to a destination and disarm cleanup."""
        record = self._require_active_file(source)
        destination_path = _absolute_path(destination)
        if destination_path == record.path:
            raise OwnedFileError("publish destination equals the owned source")
        if not destination_path.name:
            raise OwnedFileError("publish destination must name a file")
        if destination_path in self._by_path:
            raise OwnedFileError(f"publish destination is owned by this scope: {destination_path}")
        handle_problems = _close_handles(record)
        if handle_problems:
            raise OwnedFileError(
                f"could not close open handle before publish: {'; '.join(handle_problems)}"
            )
        _verify_owned_file(record, require_single_link=True, action="publish")

        destination_parent = os.open(destination_path.parent, _PARENT_FLAGS)
        try:
            os.replace(
                record.name,
                destination_path.name,
                src_dir_fd=record.parent_fd,
                dst_dir_fd=destination_parent,
            )
        finally:
            os.close(destination_parent)
        record.state = "published"
        self._by_path.pop(record.path, None)
        close_problems = _close_parent_descriptor(record)
        if close_problems:
            raise OwnedFileError("; ".join(close_problems))
        return destination_path

    def retain(self, path: str | os.PathLike[str]) -> None:
        """Disarm an owned path and leave it in place for its new owner."""
        record = self._require_active(path)
        handle_problems = _close_handles(record)
        if handle_problems:
            raise OwnedFileError(
                f"could not close open handle before retain: {'; '.join(handle_problems)}"
            )
        record.state = "retained"
        close_problems = _close_parent_descriptor(record)
        if close_problems:
            raise OwnedFileError("; ".join(close_problems))
