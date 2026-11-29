"""Helpers extracted from worker_pool.py: environment_b."""

from __future__ import annotations

import os
from contextlib import (
    ExitStack,
)
from pathlib import Path

import hephaestus.git.git_utils as git_utils
from hephaestus.agents.pyxis_artifact_io import (
    CrossNodePathBinding,
    bind_cross_node_root,
)
from hephaestus.automation.pipeline.jobs import (
    BuildTestJob,
)
from hephaestus.automation.repository_validation_runtime import (
    AdmittedRuntime,
)

from .worker_pool_auth_b import (
    _trusted_executable,
    _trusted_uv_executable,
)
from .worker_pool_errors import _HostVerificationBoundaryError
from .worker_pool_sealed_runtime import (
    _verifier_owned_runtime_environment,
)


def _repository_validation_timeout(timeout_s: int) -> float:
    """Return the finite time that remains for this validation job."""
    remaining = git_utils.remaining_operation_timeout(timeout_s)
    if remaining is None:
        raise ValueError("The validation deadline is missing.")
    return float(remaining)


def _repository_validation_executable(
    job: BuildTestJob, runtime: AdmittedRuntime | None
) -> str | None:
    """Select the sealed tool when repository metadata is present."""
    if runtime is not None:
        return str(runtime.root / "environment/bin/uv")
    return (
        _trusted_uv_executable()
        if job.argv[0] == "uv"
        else _trusted_executable(job.argv[0], path=os.defpath)
    )


def _repository_validation_host_environment(cwd: Path, runtime: AdmittedRuntime | None) -> Path:
    """Select the existing host environment or the admitted sealed environment."""
    if runtime is None:
        return _verifier_owned_runtime_environment(cwd)
    return runtime.root / "environment"


def _repository_validation_binding(
    runtime: AdmittedRuntime | None, bindings: ExitStack
) -> CrossNodePathBinding | None:
    """Retain the shared runtime path until the Pyxis command returns."""
    if runtime is None:
        return None
    binding = bind_cross_node_root(runtime.root.parent)
    bindings.callback(binding.close)
    binding.bind_path(runtime.root, kind="directory", require_read_only=True)
    return binding


def _repository_validation_argv(
    argv: tuple[str, ...], runtime: AdmittedRuntime | None
) -> tuple[str, ...]:
    """Keep legacy commands or select the sealed repository launcher."""
    if runtime is None:
        return argv
    return (str(runtime.root / "environment/bin/uv"), *argv[1:])


def _repository_validation_host_root() -> Path:
    """Select the capability root from this host package."""
    return Path(__file__).resolve().parents[3]


def _repository_validation_output(source: Path, scratch: Path) -> None:
    """Put documentation output in the bounded writable directory."""
    alias = source / "site"
    if alias.exists() or alias.is_symlink():
        raise _HostVerificationBoundaryError("repository_validation_output_conflict")
    target = scratch / "site"
    target.mkdir(mode=0o700)
    alias.symlink_to(target, target_is_directory=True)


def _repository_validation_environment(
    environment: dict[str, str], source: Path, runtime: AdmittedRuntime | None
) -> dict[str, str]:
    """Select sealed tools and source imports after generic environment settings."""
    if runtime is None:
        return environment
    sealed = runtime.root / "environment"
    return {
        **environment,
        "PATH": os.pathsep.join((str(sealed / "bin"), os.defpath)),
        "UV_PROJECT_ENVIRONMENT": str(sealed),
        "UV_OFFLINE": "1",
        "UV_NO_SYNC": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": os.pathsep.join((str(source / "src"), str(source))),
    }


def _repository_validation_mount(
    command: tuple[str, ...], runtime: AdmittedRuntime | None
) -> tuple[str, ...]:
    """Add the sealed runtime to the existing read-only Pyxis mounts."""
    if runtime is None:
        return command
    path = str(runtime.root / "environment")
    if any(character in path for character in (",", ":", "\n", "\r")):
        raise _HostVerificationBoundaryError("repository_validation_runtime_path_invalid")
    indices = [index for index, arg in enumerate(command) if arg.startswith("--container-mounts=")]
    if len(indices) != 1:
        raise _HostVerificationBoundaryError("repository_validation_mount_unavailable")
    index = indices[0]
    return (*command[:index], command[index] + f",{path}:{path}:ro", *command[index + 1 :])
