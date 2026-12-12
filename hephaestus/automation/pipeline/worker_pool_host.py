"""Helpers extracted from worker_pool.py: host."""

from __future__ import annotations

import os
from pathlib import Path

from hephaestus.automation.host_capabilities import (
    hdiutil_create_argv,
)

_FETCH_ENV_BLOCKLIST = frozenset(
    {
        "GIT_ASKPASS",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_EXEC_PATH",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_SSL_CAINFO",
        "GIT_SSL_CAPATH",
        "GIT_SSL_NO_VERIFY",
        "GIT_WORK_TREE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "SSH_ASKPASS",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    }
)


_TRUSTED_UV_CANDIDATES = (
    Path("/opt/homebrew/bin/uv"),
    Path("/usr/local/bin/uv"),
    Path.home() / ".local/bin/uv",
)


_HOST_RUNTIME_CACHE_DIRNAME = "hephaestus-host-validation-runtime"


_HOST_RUNTIME_CACHE_FORMAT = b"sealed-runtime-v6-shell-launchers"


_HOST_RUNTIME_MANIFEST_HEADER = "sealed-runtime-file-manifest-v1"


_HOST_VERIFICATION_ARCHIVE_MAX_BYTES = 64 * 1024 * 1024


_HOST_VERIFICATION_ARCHIVE_MAX_MEMBERS = 20_000


_HOST_VERIFICATION_SCRATCH_MAX_BYTES = 512 * 1024 * 1024


def _hdiutil_create_argv(image: Path) -> tuple[str, ...]:
    """Return the common fixed-size quota image command."""
    return hdiutil_create_argv(image, _HOST_VERIFICATION_SCRATCH_MAX_BYTES)


_HOST_VERIFICATION_POLL_S = 0.05


_HOST_VERIFICATION_SETUP_TIMEOUT_S = 30


_HOST_VERIFICATION_GIT_EXEC_OUTPUT_MAX_BYTES = 4096


_HOST_VERIFICATION_DIAGNOSTIC_PROCESSING_MAX_BYTES = 64 * 1024


_LINUX_RESOURCE_LIMIT_BOOTSTRAP = (
    "import os, resource, sys\n"
    "limits = ((resource.RLIMIT_CPU, int(sys.argv[1])), "
    "(resource.RLIMIT_FSIZE, int(sys.argv[2])), "
    "(resource.RLIMIT_NPROC, int(sys.argv[3])), "
    "(resource.RLIMIT_NOFILE, int(sys.argv[4])))\n"
    "for resource_id, required in limits:\n"
    "    _soft, hard = resource.getrlimit(resource_id)\n"
    "    if hard != resource.RLIM_INFINITY and hard < required:\n"
    "        raise SystemExit('required resource limit exceeds hard limit')\n"
    "    resource.setrlimit(resource_id, (required, hard))\n"
    "os.execvp(sys.argv[5], sys.argv[5:])\n"
)


def _active_process_count() -> int:
    """Return the live thread count owned by this real user id.

    ``RLIMIT_NPROC`` on Linux counts every thread of the real user, not only
    the processes. It is therefore an absolute ceiling. A fixed ceiling below
    the live baseline aborts tools that start worker threads, so the caller
    adds the intended headroom to this baseline.

    Raises:
        OSError: The ``/proc`` baseline cannot be read. The caller must fail
            closed; a low fallback ceiling would recreate the abort.

    """
    uid = os.getuid()
    entries = os.listdir("/proc")
    count = 0
    for name in entries:
        if not name.isdigit():
            continue
        task_dir = f"/proc/{name}/task"
        try:
            if os.stat(f"/proc/{name}").st_uid != uid:
                continue
            count += len(os.listdir(task_dir))
        except OSError:
            continue
    if count == 0:
        raise OSError("/proc shows no task for the current user")
    return count
