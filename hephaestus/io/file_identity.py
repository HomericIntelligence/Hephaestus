"""Bounded file identity for in-process change checks."""

from __future__ import annotations

import os


def file_identity(metadata: os.stat_result) -> tuple[int, ...]:
    """Return the stat fields that identify one file snapshot.

    Use the result only for comparison inside one process. Do not store the
    tuple or use it in a comparison across versions. The field order is part
    of the contract.
    """
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )
