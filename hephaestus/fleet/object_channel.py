"""Store private stage objects in an owner-only local spool.

The local channel implements the synchronous ``StageObjectChannel`` boundary
for one host. It uses the shared stage reference and digest contract, the
shared channel error taxonomy, and the bounded object size. It does not use
NATS, a message identifier, a thread, or a listener.

Layout::

    <spool>/stage-objects/<32-hex-reference>/
    ├── chunks/000
    ├── chunks/001
    ├── ...
    └── complete

Directories use mode ``0700``. Chunk files and the empty ``complete`` marker
use mode ``0600``. A failed write before marker creation leaves no completed
object. A read creates no file and changes no spool entry.

Body bytes are never logged.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from hephaestus.fleet.build_artifacts import read_private_file
from hephaestus.fleet.snapshot_files import node
from hephaestus.fleet.stage_contract import reference as stage_reference, sha as stage_sha
from hephaestus.nats.stage_channel import (
    MAX_OBJECT_BYTES,
    StageChannelDigestError,
    StageChannelEmptyError,
    StageChannelError,
    StageChannelTimeoutError,
    StageChannelTooLargeError,
)

MAX_CHUNK_BYTES = 16_384
"""Bound for one local spool chunk (16 KiB)."""

MAX_CHUNKS = 8
"""Bound for the chunk count of one local spool object."""

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _check_deadline(deadline: float | None, action: str) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise StageChannelTimeoutError(f"stage {action} deadline expired")


def _write_deadline(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("write timeout must be a positive number")
    return time.monotonic() + float(timeout)


def _validated_reference(value: Any) -> str:
    try:
        return stage_reference(value)
    except ValueError as exc:
        raise StageChannelError(
            "stage object reference must be 32 lowercase hex characters"
        ) from exc


def _validated_digest(value: Any) -> str:
    try:
        return stage_sha(value)
    except ValueError as exc:
        raise StageChannelError("stage object digest must be 64 lowercase hex characters") from exc


def _validate_identifier(value: Any, kind: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise StageChannelError(f"{kind} must be a bounded opaque identifier")
    return value


def _validate_body(body: Any) -> bytes:
    if not isinstance(body, bytes):
        raise StageChannelError("stage object body must be bytes")
    if len(body) == 0:
        raise StageChannelEmptyError("stage object body must not be empty")
    if len(body) > MAX_OBJECT_BYTES:
        raise StageChannelTooLargeError(
            f"stage object body exceeds the {MAX_OBJECT_BYTES} byte bound"
        )
    return body


def _require_private_directory(metadata: os.stat_result, label: str) -> None:
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise StageChannelError(f"{label} must be current-user private 0700")


@contextmanager
def _open_directory(name: str, *, dir_fd: int | None = None) -> Iterator[int]:
    """Open one directory descriptor and always close it on scope exit."""
    descriptor = os.open(name, _DIRECTORY_FLAGS, dir_fd=dir_fd)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _open_spool_root(root: Path, *, create: bool, deadline: float | None) -> Iterator[int]:
    """Open the private spool root without following an ancestor link."""
    _check_deadline(deadline, "write")
    if os.name != "posix" or any(
        not hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_CLOEXEC", "geteuid")
    ):
        raise StageChannelError("stage spool requires POSIX descriptor operations")
    if not root.is_absolute():
        raise StageChannelError("stage spool root must be absolute")
    parts = root.parts
    if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts[1:]):
        raise StageChannelError("stage spool root must be a canonical absolute path")
    descriptors: list[int] = []
    bindings: list[tuple[int, str, tuple[int, int]]] = []
    with ExitStack() as owned:
        anchor = owned.enter_context(_open_directory(parts[0]))
        descriptors.append(anchor)
        for part in parts[1:-1]:
            _check_deadline(deadline, "write")
            parent = descriptors[-1]
            child = owned.enter_context(_open_directory(part, dir_fd=parent))
            descriptors.append(child)
            bindings.append((parent, part, node(os.fstat(child))))
        _check_deadline(deadline, "write")
        parent = descriptors[-1]
        leaf_name = parts[-1]
        try:
            leaf = owned.enter_context(_open_directory(leaf_name, dir_fd=parent))
        except FileNotFoundError as exc:
            if not create:
                raise StageChannelError("stage spool root is missing") from exc
            os.mkdir(leaf_name, 0o700, dir_fd=parent)
            leaf = owned.enter_context(_open_directory(leaf_name, dir_fd=parent))
            os.fchmod(leaf, 0o700)
        metadata = os.fstat(leaf)
        bindings.append((parent, leaf_name, node(metadata)))
        _require_private_directory(metadata, "stage spool root")
        yield leaf
        for binding_parent, name, expected in bindings:
            _check_deadline(deadline, "write")
            if node(os.stat(name, dir_fd=binding_parent, follow_symlinks=False)) != expected:
                raise StageChannelError("stage spool directory identity changed")


@contextmanager
def _subdirectory(parent: int, name: str, *, create: bool, deadline: float | None) -> Iterator[int]:
    """Open or create one private child directory without following links."""
    _check_deadline(deadline, "write")
    created = False
    try:
        child = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    except FileNotFoundError as exc:
        if not create:
            raise StageChannelError(f"stage spool directory is missing: {name}") from exc
        os.mkdir(name, 0o700, dir_fd=parent)
        created = True
        child = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    try:
        if created:
            os.fchmod(child, 0o700)
        metadata = os.fstat(child)
        _require_private_directory(metadata, "stage spool directory")
        expected = node(metadata)
        if node(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected:
            raise StageChannelError("stage spool directory identity changed")
        yield child
        _check_deadline(deadline, "write")
        if node(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected:
            raise StageChannelError("stage spool directory identity changed")
    finally:
        os.close(child)


class LocalStageObjectChannel:
    """Write and read one bounded private stage object on local storage."""

    def __init__(self, spool: Path) -> None:
        """Bind the channel to one dedicated owner-only spool root."""
        self._spool = Path(spool)

    def write(
        self,
        *,
        reference: str,
        body: bytes,
        sha256: str,
        request_id: str,
        timeout: float | None = None,
    ) -> None:
        """Write one bounded object for one content reference.

        Raises:
            StageChannelError: The reference, digest, request, or body is invalid.
            StageChannelEmptyError: The body is empty.
            StageChannelTooLargeError: The body exceeds the size bound.
            StageChannelDigestError: The digest disagrees with the body, the
                reference, or existing content.
            StageChannelTimeoutError: The write deadline expired.

        """
        reference = _validated_reference(reference)
        digest = _validated_digest(sha256)
        _validate_identifier(request_id, "request id")
        body = _validate_body(body)
        if reference != digest[:32]:
            raise StageChannelDigestError("stage object reference does not match its digest")
        if hashlib.sha256(body).hexdigest() != digest:
            raise StageChannelDigestError("the caller-supplied digest does not match the body")
        deadline = _write_deadline(timeout)
        try:
            self._write_object(reference, digest, body, deadline)
        except StageChannelError:
            raise
        except (ValueError, OSError) as exc:
            raise StageChannelError(str(exc) or "stage spool write failed") from exc

    def read(self, *, reference: str, sha256: str, consumer: str) -> bytes:
        """Read and verify one completed object from the local spool.

        Raises:
            StageChannelError: The reference, digest, or consumer is invalid, or
                the stored object fails a storage check.
            StageChannelDigestError: The stored bytes do not match the digest.

        """
        reference = _validated_reference(reference)
        digest = _validated_digest(sha256)
        _validate_identifier(consumer, "consumer id")
        if reference != digest[:32]:
            raise StageChannelDigestError("stage object reference does not match its digest")
        try:
            with _open_spool_root(self._spool, create=False, deadline=None) as root:
                with _subdirectory(root, "stage-objects", create=False, deadline=None) as objects:
                    with _subdirectory(
                        objects, reference, create=False, deadline=None
                    ) as object_dir:
                        return self._read_completed_from_fds(
                            reference, object_dir, digest, deadline=None
                        )
        except StageChannelError:
            raise
        except (ValueError, OSError) as exc:
            raise StageChannelError(str(exc) or "stage spool read failed") from exc

    def _object_path(self, reference: str) -> Path:
        return self._spool / "stage-objects" / reference

    def _chunks_path(self, reference: str) -> Path:
        return self._object_path(reference) / "chunks"

    def _write_object(
        self,
        reference: str,
        digest: str,
        body: bytes,
        deadline: float | None,
    ) -> None:
        chunks = [
            body[offset : offset + MAX_CHUNK_BYTES]
            for offset in range(0, len(body), MAX_CHUNK_BYTES)
        ]
        expected_names = [f"{index:03d}" for index in range(len(chunks))]
        with _open_spool_root(self._spool, create=True, deadline=deadline) as root:
            with _subdirectory(root, "stage-objects", create=True, deadline=deadline) as objects:
                with _subdirectory(
                    objects, reference, create=True, deadline=deadline
                ) as object_dir:
                    entries = set(os.listdir(object_dir))
                    if entries - {"chunks", "complete"}:
                        raise StageChannelError("stage spool object contains unexpected entries")
                    if "complete" in entries:
                        self._read_completed_from_fds(reference, object_dir, digest, deadline)
                        return
                    with _subdirectory(
                        object_dir, "chunks", create=True, deadline=deadline
                    ) as chunks_fd:
                        existing = set(os.listdir(chunks_fd))
                        if existing - set(expected_names):
                            raise StageChannelError("stage spool contains unexpected chunk entries")
                        chunks_path = self._chunks_path(reference)
                        for name, chunk in zip(expected_names, chunks, strict=True):
                            _check_deadline(deadline, "write")
                            self._write_chunk(chunks_fd, chunks_path / name, name, chunk, deadline)
                        _check_deadline(deadline, "write")
                        entries = set(os.listdir(object_dir))
                        if entries == {"chunks", "complete"}:
                            self._read_completed_from_fds(reference, object_dir, digest, deadline)
                            return
                        if entries != {"chunks"}:
                            raise StageChannelError(
                                "stage spool object entries changed during write"
                            )
                        self._read_chunks_from(reference, chunks_fd, digest, deadline)
                    _check_deadline(deadline, "write")
                    entries = set(os.listdir(object_dir))
                    if entries == {"chunks", "complete"}:
                        self._read_completed_from_fds(reference, object_dir, digest, deadline)
                        return
                    if entries != {"chunks"}:
                        raise StageChannelError("stage spool object entries changed during write")
                    self._create_complete(reference, object_dir, digest, deadline)
                    if set(os.listdir(object_dir)) != {"chunks", "complete"}:
                        raise StageChannelError("stage spool object entries changed during write")

    def _read_completed_from_fds(
        self,
        reference: str,
        object_dir_fd: int,
        digest: str,
        deadline: float | None,
    ) -> bytes:
        _check_deadline(deadline, "write")
        entries = set(os.listdir(object_dir_fd))
        if entries - {"chunks", "complete"}:
            raise StageChannelError("stage spool object contains unexpected entries")
        if "complete" not in entries:
            raise StageChannelError("stage object is not complete")
        if "chunks" not in entries:
            raise StageChannelError("stage spool object has no chunk directory")
        complete_path = self._object_path(reference) / "complete"
        if read_private_file(complete_path, 0) != b"":
            raise StageChannelError("stage spool completion marker is invalid")
        with _subdirectory(object_dir_fd, "chunks", create=False, deadline=deadline) as chunks_fd:
            body = self._read_chunks_from(reference, chunks_fd, digest, deadline)
        _check_deadline(deadline, "write")
        if set(os.listdir(object_dir_fd)) != {"chunks", "complete"}:
            raise StageChannelError("stage spool object changed during read")
        if read_private_file(complete_path, 0) != b"":
            raise StageChannelError("stage spool completion marker changed during read")
        return body

    @staticmethod
    def _chunk_names(chunks_fd: int) -> list[str]:
        entries = sorted(os.listdir(chunks_fd))
        if not 1 <= len(entries) <= MAX_CHUNKS:
            raise StageChannelError("stage spool must contain one through eight chunks")
        expected = [f"{index:03d}" for index in range(len(entries))]
        if entries != expected:
            raise StageChannelError("stage spool chunk names must be contiguous from 000")
        return expected

    def _read_chunks_from(
        self,
        reference: str,
        chunks_fd: int,
        digest: str,
        deadline: float | None,
    ) -> bytes:
        names = self._chunk_names(chunks_fd)
        chunks_path = self._chunks_path(reference)
        pieces: list[bytes] = []
        total = 0
        for index, name in enumerate(names):
            _check_deadline(deadline, "write")
            raw = read_private_file(chunks_path / name, MAX_CHUNK_BYTES)
            last = index == len(names) - 1
            if last:
                if len(raw) == 0:
                    raise StageChannelError("the final stage chunk must not be empty")
            elif len(raw) != MAX_CHUNK_BYTES:
                raise StageChannelError("a non-final stage chunk must be 16384 bytes")
            total += len(raw)
            if total > MAX_OBJECT_BYTES:
                raise StageChannelTooLargeError(
                    f"stage object body exceeds the {MAX_OBJECT_BYTES} byte bound"
                )
            pieces.append(raw)
        _check_deadline(deadline, "write")
        if sorted(os.listdir(chunks_fd)) != names:
            raise StageChannelError("stage spool chunk entries changed during read")
        body = b"".join(pieces)
        actual = hashlib.sha256(body).hexdigest()
        if actual != digest or not actual.startswith(reference):
            raise StageChannelDigestError("stage object bytes do not match the expected digest")
        return body

    def _write_chunk(
        self,
        chunks_fd: int,
        path: Path,
        name: str,
        data: bytes,
        deadline: float | None,
    ) -> None:
        _check_deadline(deadline, "write")
        try:
            descriptor = os.open(name, _CREATE_FLAGS, 0o600, dir_fd=chunks_fd)
        except FileExistsError:
            existing = read_private_file(path, MAX_CHUNK_BYTES)
            if existing != data:
                raise StageChannelDigestError(
                    "a stage chunk for this reference differs from the expected bytes"
                ) from None
            return
        expected: tuple[int, int] | None = None
        try:
            expected = node(os.fstat(descriptor))
            os.fchmod(descriptor, 0o600)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
                or metadata.st_size != 0
            ):
                raise StageChannelError("stage spool chunk file is invalid")
            offset = 0
            while offset < len(data):
                _check_deadline(deadline, "write")
                written = os.write(descriptor, data[offset:])
                if written <= 0:
                    raise StageChannelError("stage spool chunk write made no progress")
                offset += written
            _check_deadline(deadline, "write")
            os.fsync(descriptor)
            after = os.fstat(descriptor)
            if (
                not stat.S_ISREG(after.st_mode)
                or after.st_uid != os.geteuid()
                or stat.S_IMODE(after.st_mode) != 0o600
                or after.st_nlink != 1
                or after.st_size != len(data)
            ):
                raise StageChannelError("stage spool chunk file changed during write")
            if node(os.stat(name, dir_fd=chunks_fd, follow_symlinks=False)) != node(after):
                raise StageChannelError("stage spool chunk identity changed")
            _check_deadline(deadline, "write")
            os.fsync(chunks_fd)
        except BaseException as failure:
            if expected is not None:
                try:
                    if node(os.stat(name, dir_fd=chunks_fd, follow_symlinks=False)) == expected:
                        os.unlink(name, dir_fd=chunks_fd)
                except OSError as cleanup_error:
                    failure.add_note(f"Stage spool chunk cleanup is incomplete: {cleanup_error}")
            raise
        finally:
            os.close(descriptor)

    def _create_complete(
        self,
        reference: str,
        object_dir_fd: int,
        digest: str,
        deadline: float | None,
    ) -> None:
        _check_deadline(deadline, "write")
        try:
            descriptor = os.open("complete", _CREATE_FLAGS, 0o600, dir_fd=object_dir_fd)
        except FileExistsError:
            self._read_completed_from_fds(reference, object_dir_fd, digest, deadline)
            return
        expected: tuple[int, int] | None = None
        try:
            expected = node(os.fstat(descriptor))
            os.fchmod(descriptor, 0o600)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
                or metadata.st_size != 0
            ):
                raise StageChannelError("stage spool completion marker is invalid")
            _check_deadline(deadline, "write")
            os.fsync(descriptor)
            if node(os.stat("complete", dir_fd=object_dir_fd, follow_symlinks=False)) != expected:
                raise StageChannelError("stage spool completion marker identity changed")
            _check_deadline(deadline, "write")
            os.fsync(object_dir_fd)
        except BaseException as failure:
            if expected is not None:
                try:
                    if (
                        node(
                            os.stat(
                                "complete",
                                dir_fd=object_dir_fd,
                                follow_symlinks=False,
                            )
                        )
                        == expected
                    ):
                        os.unlink("complete", dir_fd=object_dir_fd)
                except OSError as cleanup_error:
                    failure.add_note(
                        f"Stage spool completion cleanup is incomplete: {cleanup_error}"
                    )
            raise
        finally:
            os.close(descriptor)
