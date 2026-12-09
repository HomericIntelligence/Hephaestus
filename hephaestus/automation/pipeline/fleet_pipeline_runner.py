"""Public entry for one admitted Fleet run through the normal coordinator.

Two routes select the executor: the cross-host placement route (default)
and the legacy single-host local-source route (explicitly selected with
``mode="local-source"`` on the attempt). The local route requires the
private spool and the local worker exchange; the cross-host route requires
the private NATS channel and the GitHub reader. The plan body always comes
from GitHub — the runner never reads a local plan from disk.
"""

from __future__ import annotations

import asyncio
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from hephaestus.automation.current_plan import read_current_plan

from .coordinator import _build_pipeline_coordinator, _github_accessor
from .fleet_execution import (
    FleetAttempt,
    FleetController,
    FleetExecutor,
    PrivateWorkerExchange,
    validate_fleet_config,
)

if TYPE_CHECKING:
    from .coordinator_types import PipelineConfig
    from .stage_executor import GitHubPublicationReader, StageChannel


async def run_fleet_pipeline(
    config: PipelineConfig,
    *,
    attempt: FleetAttempt,
    private_spool: Path,
    worker_exchange: PrivateWorkerExchange | None = None,
    tests_command: str | None = None,
    target_id: str | None = None,
) -> int:
    """Run the normal coordinator with a caller-owned admitted Fleet connection."""
    github, _ = _github_accessor(config)
    executor = FleetExecutor(
        attempt,
        client=client,
        loop=asyncio.get_running_loop(),
        private_spool=private_spool,
        worker_exchange=worker_exchange,
        plan_reader=lambda: read_current_plan(attempt.issue, github),
        github=github,
    )
    if attempt.mode == "placement":
        # Establish the stage session through the legacy intake before any
        # dispatch: the contained worker refuses a run-stage with a supplied
        # or derived targetId that is not a real admitted session. The
        # verified session id is what every route forwards.
        target_id = await executor.establish_session()
        executor._target_id = target_id
    validate_fleet_config(config, executor)
    coordinator = _build_pipeline_coordinator(
        config, fleet_executor=executor, install_signals=False, github=github
    )
    run = asyncio.create_task(asyncio.to_thread(coordinator.run))
    try:
        return await asyncio.shield(run)
    except asyncio.CancelledError:
        coordinator.shutdown_event.set()
        coordinator.worker_shutdown_event.set()
        coordinator._wake_completion_wait()
        await asyncio.shield(run)
        raise
