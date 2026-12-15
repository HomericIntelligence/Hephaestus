"""Reject a result from an older stage generation."""

from __future__ import annotations

import pytest

from hephaestus.fleet.stage_contract import bind_result
from tests.unit.fleet.test_stage_contract import command, result


def test_older_generation_result_is_rejected() -> None:
    """An older worker cannot bind its result to the current command."""
    admitted = command(
        generation=2,
        assignment={
            "workerId": "worker-a",
            "poolId": "pool-a",
            "host": "worker-host",
            "allocationId": "allocation-2",
            "generation": 2,
        },
    )

    with pytest.raises(ValueError, match="generation differs"):
        bind_result(admitted, result(command(), generation=1))
