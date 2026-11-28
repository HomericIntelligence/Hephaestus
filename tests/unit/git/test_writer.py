"""Behavior tests for the single direct/writer transition machine.

Issue #3523 (W11e, family 1) claimed eight duplicated transition methods. The
current library module already routes each direct entry point to one shared
writer operation. These tests pin that routing and the parameter translation so
a later change cannot silently reintroduce a second implementation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from hephaestus.git import writer

WRITER = cast(Any, writer)


@pytest.fixture
def handoff() -> Any:
    """Return an active handoff without acquiring a lane lock."""
    instance = object.__new__(WRITER.ImplementationWriterHandoff)
    object.__setattr__(instance, "_active", True)
    return instance


@pytest.mark.parametrize(
    ("direct_name", "writer_name", "kwargs", "expected", "callable_names"),
    [
        (
            "_arm_direct_transition",
            "_arm_writer_transition",
            {
                "path": Path("/repo"),
                "predecessor_generation": 3,
                "predecessor_revision": "old",
                "predecessor_branch": "refs/heads/main",
                "branch": "feature",
                "base_sha": "new",
            },
            {
                "path": Path("/repo"),
                "predecessor_generation": 3,
                "predecessor_revision": "old",
                "predecessor_detached": False,
                "predecessor_branch": "main",
                "successor_branch": "feature",
                "successor_revision": "new",
                "transition": "direct",
                "journal_digest": "",
                "target_ref_revision": None,
            },
            ("journal_validator", "phase_writer", "commit_writer"),
        ),
        (
            "_validate_direct_transition",
            "_validate_writer_transition",
            {
                "path": Path("/repo"),
                "predecessor_revision": "old",
                "predecessor_branch": None,
                "branch": "feature",
                "base_sha": "new",
                "target_ref_revision": "ref-rev",
            },
            {
                "path": Path("/repo"),
                "predecessor_revision": "old",
                "predecessor_detached": True,
                "predecessor_branch": None,
                "successor_branch": "feature",
                "successor_revision": "new",
                "transition": "direct",
                "target_ref_revision": "ref-rev",
            },
            (),
        ),
        (
            "_consume_direct_transition",
            "_consume_writer_transition",
            {
                "path": Path("/repo"),
                "predecessor_revision": "old",
                "predecessor_branch": "refs/heads/main",
                "branch": "feature",
                "base_sha": "new",
            },
            {
                "path": Path("/repo"),
                "predecessor_revision": "old",
                "predecessor_detached": False,
                "predecessor_branch": "main",
                "successor_branch": "feature",
                "successor_revision": "new",
                "transition": "direct",
                "target_ref_revision": None,
            },
            (),
        ),
    ],
)
def test_direct_entry_point_routes_to_one_writer_operation(
    handoff: Any,
    direct_name: str,
    writer_name: str,
    kwargs: dict[str, Any],
    expected: dict[str, Any],
    callable_names: tuple[str, ...],
) -> None:
    """Verify a direct entry point delegates with the original arguments."""
    sentinel = object()
    with patch.object(
        WRITER.ImplementationWriterHandoff,
        writer_name,
        autospec=True,
        return_value=sentinel,
    ) as shared:
        result = getattr(handoff, direct_name)(**kwargs)

    assert shared.call_args.args[0] is handoff
    for name, value in expected.items():
        assert shared.call_args.kwargs[name] == value
    for name in callable_names:
        callback = shared.call_args.kwargs[name]
        assert callable(callback)
        if name == "phase_writer":
            assert callback("digest", "phase") is None
        else:
            assert callback("digest") is None
    assert set(shared.call_args.kwargs) == set(expected) | set(callable_names)
    if direct_name == "_consume_direct_transition":
        assert result is sentinel


def test_consumed_evidence_direct_entry_point_routes_to_one_writer_operation(
    handoff: Any,
) -> None:
    """Verify consumed-evidence validation shares the writer implementation."""
    evidence = object()
    with patch.object(
        WRITER.ImplementationWriterHandoff,
        "_validate_consumed_writer_transition",
        autospec=True,
    ) as shared:
        handoff._validate_consumed_direct_transition(
            evidence,
            path=Path("/repo"),
            predecessor_generation=7,
            predecessor_revision="old",
            predecessor_branch="refs/heads/main",
            branch="feature",
        )

    assert shared.call_args.args == (handoff, evidence)
    assert shared.call_args.kwargs == {
        "path": Path("/repo"),
        "predecessor_generation": 7,
        "predecessor_revision": "old",
        "predecessor_detached": False,
        "predecessor_branch": "refs/heads/main",
        "branch": "feature",
        "successor_revision": None,
        "transition": "direct",
        "journal_digest": None,
    }
