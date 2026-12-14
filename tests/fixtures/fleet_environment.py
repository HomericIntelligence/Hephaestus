"""Share fleet test fixtures: synthetic metadata and process environments."""

from __future__ import annotations

import json
import os
from pathlib import Path

from hephaestus.fleet.attachment import binding_digest
from hephaestus.fleet.containment import ContainerSpec
from hephaestus.fleet.environments import EnvironmentLease


def git_environment() -> dict[str, str]:
    """Return the inherited environment without Git repository overrides.

    A pre-commit hook exports ``GIT_DIR`` and ``GIT_WORK_TREE`` for the parent
    repository. An inherited value would make a ``git -C <worktree>`` read use
    that repository and record the wrong revision.
    """
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def environment_lease(
    *,
    worker_id: str,
    session_id: str,
    generation: int,
    environment_id: str,
    container_id: str,
    image_digest: str,
    workspace: Path,
    attachment_program: Path,
    execution_id: str,
    socket_path: Path,
    lease_id: str,
) -> EnvironmentLease:
    """Use a consistent canonical document for parser and routing-only fixtures."""
    spec = ContainerSpec(
        worker_id, session_id, execution_id, generation, workspace, image_digest, 1, 1024**3, 128
    )
    document = {
        "schema": "hi/fleet/containment/v1",
        "leaseId": lease_id,
        "spec": spec.document(),
        "engine": {"socket": "/synthetic-unstarted-engine.sock", "ownerUid": 0},
        "containerId": container_id,
    }
    return EnvironmentLease(
        worker_id=worker_id,
        session_id=session_id,
        generation=generation,
        environment_id=environment_id,
        container_id=container_id,
        image_digest=image_digest,
        workspace=workspace,
        attachment_program=attachment_program,
        execution_id=execution_id,
        socket_path=socket_path,
        lease_id=lease_id,
        binding_digest=binding_digest(document),
        binding_document=json.dumps(document, sort_keys=True),
    )
