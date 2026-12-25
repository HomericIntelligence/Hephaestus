"""Behavior tests for the local private stage-object spool."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from hephaestus.fleet.object_channel import (
    MAX_CHUNK_BYTES,
    MAX_CHUNKS,
    LocalStageObjectChannel,
)
from hephaestus.fleet.stage_contract import reference, sha
from hephaestus.nats.stage_channel import (
    MAX_OBJECT_BYTES,
    StageChannelDigestError,
    StageChannelEmptyError,
    StageChannelError,
    StageChannelTooLargeError,
)

pytestmark = [pytest.mark.precommit, pytest.mark.requires_posix]


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _spool(tmp_path: Path) -> Path:
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    spool.chmod(0o700)
    return spool


def _write(
    channel: LocalStageObjectChannel, body: bytes, request_id: str = "command-0001"
) -> tuple[str, str]:
    digest = _digest(body)
    ref = digest[:32]
    channel.write(reference=ref, body=body, sha256=digest, request_id=request_id)
    return ref, digest


def _read(channel: LocalStageObjectChannel, ref: str, digest: str) -> bytes:
    return channel.read(reference=ref, sha256=digest, consumer="reader-1")


def _tree(root: Path) -> dict[str, tuple[Any, ...]]:
    """Record names, modes, owners, links, and bytes without following links."""
    entries: dict[str, tuple[Any, ...]] = {}
    if not os.path.lexists(root):
        return entries

    def visit(path: Path, label: str) -> None:
        metadata = os.lstat(path)
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISLNK(metadata.st_mode):
            entries[label] = ("symlink", mode, os.readlink(path))
            return
        if stat.S_ISDIR(metadata.st_mode):
            entries[label] = ("directory", mode, metadata.st_uid)
            for name in sorted(os.listdir(path)):
                child = f"{label}/{name}" if label else name
                visit(path / name, child)
            return
        if stat.S_ISREG(metadata.st_mode):
            entries[label] = (
                "file",
                mode,
                metadata.st_uid,
                metadata.st_nlink,
                metadata.st_size,
                path.read_bytes(),
            )
            return
        entries[label] = ("other", mode, metadata.st_uid, metadata.st_nlink)

    visit(root, "")
    return entries


def test_round_trip_uses_stage_contract(tmp_path: Path) -> None:
    """Write and read binary bytes through the existing stage contract."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"\x00private binary\xff body"
    digest = _digest(body)
    ref = digest[:32]
    assert reference(ref) == ref
    assert sha(digest) == digest

    channel.write(reference=ref, body=body, sha256=digest, request_id="command-0001")

    object_dir = spool / "stage-objects" / ref
    assert stat.S_IMODE((spool / "stage-objects").stat().st_mode) == 0o700
    assert stat.S_IMODE(object_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((object_dir / "chunks").stat().st_mode) == 0o700
    chunk = object_dir / "chunks" / "000"
    marker = object_dir / "complete"
    assert stat.S_IMODE(chunk.stat().st_mode) == 0o600
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert chunk.read_bytes() == body
    assert marker.read_bytes() == b""

    before = _tree(spool)
    assert channel.read(reference=ref, sha256=digest, consumer="reader-1") == body
    assert _tree(spool) == before


@pytest.mark.parametrize(
    ("size", "expected_chunks"),
    [
        (1, 1),
        (MAX_CHUNK_BYTES, 1),
        (MAX_CHUNK_BYTES + 1, 2),
        (MAX_OBJECT_BYTES, MAX_CHUNKS),
    ],
)
def test_chunk_boundaries_and_reassembly(tmp_path: Path, size: int, expected_chunks: int) -> None:
    """Split bodies at exact chunk boundaries and reassemble them in order."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = (bytes(range(256)) * ((size + 255) // 256))[:size]
    ref, digest = _write(channel, body)

    chunk_dir = spool / "stage-objects" / ref / "chunks"
    names = sorted(os.listdir(chunk_dir))
    assert names == [f"{index:03d}" for index in range(expected_chunks)]
    assert all(stat.S_IMODE((chunk_dir / name).stat().st_mode) == 0o600 for name in names)
    assert all((chunk_dir / name).stat().st_size == MAX_CHUNK_BYTES for name in names[:-1])
    assert b"".join((chunk_dir / name).read_bytes() for name in names) == body
    assert _read(channel, ref, digest) == body


def test_digest_mismatch_is_named_and_keeps_no_new_file(tmp_path: Path) -> None:
    """Reject caller and stored digest mismatches without changing the spool."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"stage body"
    digest = _digest(body)
    ref = digest[:32]
    before = _tree(spool)

    wrong_digest = _digest(b"other body")
    with pytest.raises(StageChannelDigestError, match="digest"):
        channel.write(
            reference=wrong_digest[:32],
            body=body,
            sha256=wrong_digest,
            request_id="req-1",
        )
    assert _tree(spool) == before

    with pytest.raises(StageChannelDigestError, match="reference"):
        channel.write(
            reference="0" * 32,
            body=body,
            sha256=digest,
            request_id="req-1",
        )
    assert _tree(spool) == before

    _write(channel, body)
    chunk = spool / "stage-objects" / ref / "chunks" / "000"
    tampered = bytearray(chunk.read_bytes())
    tampered[0] ^= 0xFF
    chunk.write_bytes(bytes(tampered))
    chunk.chmod(0o600)
    before = _tree(spool)
    with pytest.raises(StageChannelDigestError):
        _read(channel, ref, digest)
    assert _tree(spool) == before

    with pytest.raises(StageChannelDigestError):
        channel.write(reference=ref, body=body, sha256=digest, request_id="req-conflict")
    assert _tree(spool) == before


def test_oversize_object_is_rejected_before_effects(tmp_path: Path) -> None:
    """Reject an object above 128 KiB before any spool path is created."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"x" * (MAX_OBJECT_BYTES + 1)
    digest = _digest(body)
    before = _tree(spool)
    with pytest.raises(StageChannelTooLargeError):
        channel.write(reference=digest[:32], body=body, sha256=digest, request_id="req-1")
    assert _tree(spool) == before


def test_empty_object_is_rejected_before_effects(tmp_path: Path) -> None:
    """Reject an empty body with the shared empty-object error."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    digest = _digest(b"")
    before = _tree(spool)
    with pytest.raises(StageChannelEmptyError):
        channel.write(reference=digest[:32], body=b"", sha256=digest, request_id="req-1")
    assert _tree(spool) == before


def test_partial_write_publishes_no_completion_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep verified chunks unreachable after failure, then retry in place."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"A" * MAX_CHUNK_BYTES + b"B" * 37
    digest = _digest(body)
    ref = digest[:32]
    real_write_chunk = channel._write_chunk
    calls = 0

    def failing(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected chunk failure")
        real_write_chunk(*args, **kwargs)

    monkeypatch.setattr(channel, "_write_chunk", failing)
    with pytest.raises(StageChannelError) as caught:
        channel.write(reference=ref, body=body, sha256=digest, request_id="req-partial")
    assert isinstance(caught.value.__cause__, OSError)

    object_dir = spool / "stage-objects" / ref
    assert not (object_dir / "complete").exists()
    assert sorted(os.listdir(object_dir / "chunks")) == ["000"]
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    first = object_dir / "chunks" / "000"
    first_metadata = first.stat()

    monkeypatch.setattr(channel, "_write_chunk", real_write_chunk)
    channel.write(reference=ref, body=body, sha256=digest, request_id="req-retry")
    assert first.stat().st_ino == first_metadata.st_ino
    assert first.stat().st_mtime_ns == first_metadata.st_mtime_ns
    assert (object_dir / "complete").exists()
    assert _read(channel, ref, digest) == body


def test_duplicate_chunks_are_idempotent(tmp_path: Path) -> None:
    """A completed duplicate write keeps every chunk and marker untouched."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"D" * MAX_CHUNK_BYTES + b"tail"
    ref, digest = _write(channel, body, request_id="req-a")
    object_dir = spool / "stage-objects" / ref

    def identity(path: Path) -> tuple[int, int, int, int]:
        metadata = os.lstat(path)
        return (
            metadata.st_dev,
            metadata.st_ino,
            stat.S_IMODE(metadata.st_mode),
            metadata.st_nlink,
        )

    paths = [*sorted((object_dir / "chunks").iterdir()), object_dir / "complete"]
    before = {path.name: (identity(path), path.read_bytes()) for path in paths}
    membership = sorted(str(path.relative_to(object_dir)) for path in object_dir.rglob("*"))

    channel.write(reference=ref, body=body, sha256=digest, request_id="req-b")

    after = {path.name: (identity(path), path.read_bytes()) for path in paths}
    assert after == before
    assert sorted(str(path.relative_to(object_dir)) for path in object_dir.rglob("*")) == membership
    assert len(list(object_dir.glob("complete"))) == 1
    assert _read(channel, ref, digest) == body


@pytest.mark.parametrize(
    "kind",
    [
        "leaf-symlink",
        "chunks-symlink",
        "reference-symlink",
        "chunk-hardlink",
    ],
)
def test_read_rejects_symlink_and_hard_link(tmp_path: Path, kind: str) -> None:
    """Reject leaf and ancestor symbolic links and hard-linked spool files."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"symlink guard body"
    ref, digest = _write(channel, body)
    object_dir = spool / "stage-objects" / ref
    chunk = object_dir / "chunks" / "000"

    if kind == "leaf-symlink":
        outside = tmp_path / "chunk-copy"
        outside.write_bytes(chunk.read_bytes())
        outside.chmod(0o600)
        chunk.unlink()
        chunk.symlink_to(outside)
    elif kind == "chunks-symlink":
        outside = tmp_path / "chunks-copy"
        (object_dir / "chunks").rename(outside)
        (object_dir / "chunks").symlink_to(outside)
    elif kind == "reference-symlink":
        outside = tmp_path / "object-copy"
        object_dir.rename(outside)
        object_dir.symlink_to(outside)
    else:
        os.link(chunk, spool / "chunk-hardlink")

    before = _tree(spool)
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert _tree(spool) == before


def test_spool_root_creation_failure_closes_opened_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close every opened spool descriptor when root setup fails after open."""
    spool = tmp_path / "new-spool"
    channel = LocalStageObjectChannel(spool)
    body = b"descriptor cleanup body"
    digest = _digest(body)
    opened: list[int] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close

    def tracked_open(*args: Any, **kwargs: Any) -> int:
        descriptor = real_open(*args, **kwargs)
        opened.append(descriptor)
        return descriptor

    def tracked_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def failing_fchmod(descriptor: int, mode: int) -> None:
        raise OSError("injected chmod failure")

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(os, "close", tracked_close)
    monkeypatch.setattr(os, "fchmod", failing_fchmod)
    with pytest.raises(StageChannelError):
        channel.write(reference=digest[:32], body=body, sha256=digest, request_id="req-1")
    assert opened
    assert sorted(opened) == sorted(closed)


def test_unauthorized_spool_writer_is_rejected_before_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject a public root and a foreign-owned root before any spool write."""
    body = b"authorization body"
    digest = _digest(body)
    ref = digest[:32]

    public = tmp_path / "public-spool"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    channel = LocalStageObjectChannel(public)
    with pytest.raises(StageChannelError):
        channel.write(reference=ref, body=body, sha256=digest, request_id="req-1")
    assert list(public.iterdir()) == []
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert list(public.iterdir()) == []

    private = tmp_path / "foreign-spool"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    expected = private.stat()
    real_fstat = os.fstat
    observed = False

    def foreign(descriptor: int) -> os.stat_result:
        nonlocal observed
        metadata = real_fstat(descriptor)
        if (metadata.st_dev, metadata.st_ino) == (expected.st_dev, expected.st_ino):
            observed = True
            fields = list(metadata)
            fields[4] = os.geteuid() + 1
            return os.stat_result(fields)
        return metadata

    monkeypatch.setattr(os, "fstat", foreign)
    foreign_channel = LocalStageObjectChannel(private)
    with pytest.raises(StageChannelError):
        foreign_channel.write(reference=ref, body=body, sha256=digest, request_id="req-1")
    assert observed
    assert list(private.iterdir()) == []


@pytest.mark.parametrize(
    "target",
    ["chunk-directory", "chunk-fifo", "complete-directory", "complete-fifo"],
)
def test_read_rejects_directory_and_non_regular_file(tmp_path: Path, target: str) -> None:
    """Reject a directory or FIFO at either spool leaf."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"regular file guard"
    ref, digest = _write(channel, body)
    object_dir = spool / "stage-objects" / ref
    leaf = object_dir / "chunks" / "000" if target.startswith("chunk") else object_dir / "complete"
    leaf.unlink()
    if target.endswith("directory"):
        leaf.mkdir(mode=0o700)
    else:
        os.mkfifo(leaf, 0o600)

    before = _tree(spool)
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert _tree(spool) == before


@pytest.mark.parametrize(
    ("reference_value", "digest_value", "consumer_value"),
    [
        ("../" + "a" * 29, "a" * 64, "reader-1"),
        ("A" * 32, "a" * 64, "reader-1"),
        ("a" * 32, "../" + "a" * 61, "reader-1"),
        ("a" * 32, "a" * 64, "../reader"),
        ("a" * 32, "a" * 64, ""),
        ("a" * 32, "a" * 64, "x" * 129),
        ("a" * 32, "b" * 64, "reader-1"),
    ],
)
def test_read_rejects_traversal_before_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reference_value: str,
    digest_value: str,
    consumer_value: str,
) -> None:
    """Reject invalid read inputs before any filesystem operation."""
    channel = LocalStageObjectChannel(_spool(tmp_path))
    called: list[tuple[Any, Any]] = []

    def deny(*args: Any, **kwargs: Any) -> Any:
        called.append((args, kwargs))
        raise AssertionError("filesystem access before validation")

    monkeypatch.setattr(os, "open", deny)
    monkeypatch.setattr(os, "listdir", deny)
    with pytest.raises(StageChannelError):
        channel.read(
            reference=reference_value,
            sha256=digest_value,
            consumer=consumer_value,
        )
    assert called == []


@pytest.mark.parametrize(
    "kind",
    [
        "chunk-public",
        "complete-public",
        "chunks-dir-public",
        "reference-dir-public",
        "chunk-wrong-owner",
        "complete-wrong-owner",
        "reference-dir-wrong-owner",
    ],
)
def test_read_rejects_wrong_owner_and_public_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Reject public modes and foreign owner metadata at each read boundary."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"owner mode body"
    ref, digest = _write(channel, body)
    object_dir = spool / "stage-objects" / ref
    paths = {
        "chunk": object_dir / "chunks" / "000",
        "complete": object_dir / "complete",
        "chunks-dir": object_dir / "chunks",
        "reference-dir": object_dir,
    }
    if kind.endswith("public"):
        prefix = kind.removesuffix("-public")
        target = paths[prefix]
        target.chmod(0o755 if target.is_dir() else 0o644)
        before = _tree(spool)
        with pytest.raises(StageChannelError):
            _read(channel, ref, digest)
        assert _tree(spool) == before
        return

    prefix = kind.removesuffix("-wrong-owner")
    target = paths[prefix]
    expected = target.stat()
    real_fstat = os.fstat
    observed = False

    def foreign(descriptor: int) -> os.stat_result:
        nonlocal observed
        metadata = real_fstat(descriptor)
        if (metadata.st_dev, metadata.st_ino) == (expected.st_dev, expected.st_ino):
            observed = True
            fields = list(metadata)
            fields[4] = os.geteuid() + 1
            return os.stat_result(fields)
        return metadata

    monkeypatch.setattr(os, "fstat", foreign)
    before = _tree(spool)
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert observed
    assert _tree(spool) == before


def test_read_rejects_file_changed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Detect a deterministic leaf mutation after the descriptor check."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"initial body"
    ref, digest = _write(channel, body)
    chunk = spool / "stage-objects" / ref / "chunks" / "000"
    real_stat = os.stat
    observed = False

    def mutated_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal observed
        if not observed and path == "000" and kwargs.get("follow_symlinks") is False:
            observed = True
            chunk.write_bytes(body + b"changed")
            chunk.chmod(0o600)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", mutated_stat)
    with pytest.raises(StageChannelError, match="changed"):
        _read(channel, ref, digest)
    assert observed
    assert chunk.read_bytes() == body + b"changed"


def test_read_rejects_missing_or_incomplete_object(tmp_path: Path) -> None:
    """Reject a missing object and an unmarked chunk set without creating files."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"incomplete object body"
    digest = _digest(body)
    ref = digest[:32]
    before = _tree(spool)
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert _tree(spool) == before

    objects = spool / "stage-objects"
    objects.mkdir(mode=0o700)
    objects.chmod(0o700)
    object_dir = objects / ref
    object_dir.mkdir(mode=0o700)
    object_dir.chmod(0o700)
    chunks = object_dir / "chunks"
    chunks.mkdir(mode=0o700)
    chunks.chmod(0o700)
    chunk = chunks / "000"
    chunk.write_bytes(body)
    chunk.chmod(0o600)
    before = _tree(spool)
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert _tree(spool) == before
    assert not (object_dir / "complete").exists()


@pytest.mark.parametrize(
    "kind",
    [
        "extra-chunk-name",
        "chunk-gap",
        "short-non-final",
        "empty-final",
        "no-chunks",
        "missing-chunks-directory",
        "oversized-chunk",
    ],
)
def test_read_enforces_chunk_membership_and_sizes(tmp_path: Path, kind: str) -> None:
    """Reject non-contiguous names, extra entries, and wrong chunk sizes."""
    spool = _spool(tmp_path)
    channel = LocalStageObjectChannel(spool)
    body = b"a" * MAX_CHUNK_BYTES + b"b" * 10
    if kind in {"empty-final", "no-chunks", "missing-chunks-directory"}:
        body = b"single chunk"
    ref, digest = _write(channel, body)
    object_dir = spool / "stage-objects" / ref
    chunks = object_dir / "chunks"

    if kind == "extra-chunk-name":
        extra = chunks / "extra"
        extra.write_bytes(b"x")
        extra.chmod(0o600)
    elif kind == "chunk-gap":
        (chunks / "001").rename(chunks / "002")
    elif kind == "short-non-final":
        (chunks / "000").write_bytes(b"short")
        (chunks / "000").chmod(0o600)
    elif kind == "empty-final":
        (chunks / "000").write_bytes(b"")
        (chunks / "000").chmod(0o600)
    elif kind == "no-chunks":
        (chunks / "000").unlink()
    elif kind == "missing-chunks-directory":
        (chunks / "000").unlink()
        chunks.rmdir()
    else:
        oversized = chunks / "000"
        oversized.write_bytes(b"z" * (MAX_CHUNK_BYTES + 1))
        oversized.chmod(0o600)

    before = _tree(spool)
    with pytest.raises(StageChannelError):
        _read(channel, ref, digest)
    assert _tree(spool) == before
