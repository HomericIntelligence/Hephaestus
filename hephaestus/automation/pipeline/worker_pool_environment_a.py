"""Helpers extracted from worker_pool.py: environment_a."""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

from hephaestus.automation.pipeline.diagnostics import (
    _JOB_RESULT_ERROR_MAX as _ERR_MAX,
)
from hephaestus.automation.pipeline.jobs import (
    BuildTestJob,
    JobResult,
)
from hephaestus.git.runtime import (
    current_operation_shutdown,
)
from hephaestus.git.snapshot import (
    _controlled_git_env,
    _GitInspectionResourceLimitError,
    _run_bounded_git_output,
)
from hephaestus.io.utils import write_secure

from .worker_pool_errors import _HostVerificationBoundaryError
from .worker_pool_host import (
    _HOST_VERIFICATION_ARCHIVE_MAX_BYTES,
    _HOST_VERIFICATION_ARCHIVE_MAX_MEMBERS,
    _HOST_VERIFICATION_SETUP_TIMEOUT_S,
)
from .worker_pool_verification import _seal_host_runtime


def _checkout_matches_immutable_head(checkout: Path, expected_head_sha: str) -> str | None:
    """Return an error when *checkout* no longer names the expected clean commit."""
    env = _controlled_git_env()
    try:
        head = subprocess.run(
            ("git", "rev-parse", "HEAD"),
            cwd=str(checkout),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if head.returncode != 0 or head.stdout.strip() != expected_head_sha:
            return "review_checkout_head_changed"
        for argv in (
            ("git", "diff", "--quiet", expected_head_sha, "--"),
            ("git", "diff", "--cached", "--quiet", expected_head_sha, "--"),
        ):
            clean = subprocess.run(
                argv,
                cwd=str(checkout),
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if clean.returncode != 0:
                return "review_checkout_not_clean"
    except (OSError, subprocess.TimeoutExpired):
        return "review_checkout_verification_failed"
    return None


def _extract_immutable_archive(archive: bytes, destination: Path) -> None:
    """Extract a Git archive while rejecting links and path traversal."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        members = tar.getmembers()
        if len(members) > _HOST_VERIFICATION_ARCHIVE_MAX_MEMBERS:
            raise _HostVerificationBoundaryError("git_archive_member_limit_exceeded")
        declared_size = 0
        for member in members:
            member_path = Path(member.name)
            if (
                member_path.is_absolute()
                or ".." in member_path.parts
                or member.issym()
                or member.islnk()
                or member.isdev()
            ):
                raise _HostVerificationBoundaryError("unsafe_git_archive_member")
            declared_size += member.size
            if declared_size > _HOST_VERIFICATION_ARCHIVE_MAX_BYTES:
                raise _HostVerificationBoundaryError("git_archive_size_limit_exceeded")
        # Materialize only regular files and directories ourselves.  This
        # avoids tarfile's version-dependent extraction filters and keeps the
        # already-validated destination as the sole write root.
        for member in members:
            target = destination / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                target.chmod(member.mode & 0o777)
                continue
            if not member.isfile():
                raise _HostVerificationBoundaryError("unsupported_git_archive_member")
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = tar.extractfile(member)
            if extracted is None:
                raise _HostVerificationBoundaryError("unreadable_git_archive_member")
            with extracted, target.open("wb") as output:
                shutil.copyfileobj(extracted, output)
            target.chmod(member.mode & 0o777)


def _bounded_git_archive(
    checkout: Path, expected_head_sha: str, timeout_s: int
) -> tuple[bytes, str]:
    """Export one commit within the active deadline and archive size limit."""
    try:
        output = _run_bounded_git_output(
            ("git", "archive", "--format=tar", expected_head_sha),
            cwd=checkout,
            timeout=timeout_s,
            max_bytes=_HOST_VERIFICATION_ARCHIVE_MAX_BYTES,
            retain_text=True,
            env=_controlled_git_env(),
            shutdown=current_operation_shutdown(),
        )
    except _GitInspectionResourceLimitError as exc:
        raise _HostVerificationBoundaryError("git_archive_size_limit_exceeded") from exc
    except subprocess.CalledProcessError as exc:
        stderr_tail = str(exc.stderr or "")[-_ERR_MAX:]
        raise _HostVerificationBoundaryError(
            f"immutable_source_snapshot_failed:{stderr_tail}"
        ) from exc
    # The shared reader uses surrogateescape to preserve every output byte.
    return output.text.encode("utf-8", errors="surrogateescape"), ""


def _prepare_immutable_git_metadata(
    checkout: Path, expected_head_sha: str, source: Path, root: Path, git_executable: str
) -> Path:
    """Attach a sealed Git snapshot so repository-aware tests remain valid.

    ``git archive`` deliberately omits ``.git``. Several unit tests inspect
    only Git's tracked inventory or commit graph, so prepare a separate local
    bare clone at the already-proven head and point the archive's ``.git``
    control file to it. Both source and metadata are read-only to PR code once
    the macOS sandbox starts.
    """
    metadata = root / "metadata.git"
    env = _controlled_git_env()
    try:
        clone = subprocess.run(
            (git_executable, "clone", "--bare", "--no-local", str(checkout), str(metadata)),
            env=env,
            capture_output=True,
            text=True,
            timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
            check=False,
        )
        if clone.returncode != 0:
            raise _HostVerificationBoundaryError("immutable_git_metadata_snapshot_failed")
        head = subprocess.run(
            (git_executable, f"--git-dir={metadata}", "rev-parse", "HEAD"),
            env=env,
            capture_output=True,
            text=True,
            timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
            check=False,
        )
        if head.returncode != 0 or head.stdout.strip() != expected_head_sha:
            raise _HostVerificationBoundaryError("immutable_git_metadata_head_changed")
        for key, value in (("core.bare", "false"), ("core.worktree", str(source.resolve()))):
            configured = subprocess.run(
                (git_executable, f"--git-dir={metadata}", "config", key, value),
                env=env,
                capture_output=True,
                text=True,
                timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
                check=False,
            )
            if configured.returncode != 0:
                raise _HostVerificationBoundaryError("immutable_git_metadata_setup_failed")
        origin = subprocess.run(
            (git_executable, "-C", str(checkout), "remote", "get-url", "origin"),
            env=env,
            capture_output=True,
            text=True,
            timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
            check=False,
        )
        if origin.returncode == 0 and (origin_url := origin.stdout.strip()):
            configured_origin = subprocess.run(
                (
                    git_executable,
                    f"--git-dir={metadata}",
                    "remote",
                    "set-url",
                    "origin",
                    origin_url,
                ),
                env=env,
                capture_output=True,
                text=True,
                timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
                check=False,
            )
            if configured_origin.returncode != 0:
                raise _HostVerificationBoundaryError("immutable_git_metadata_setup_failed")
        write_secure(source / ".git", f"gitdir: {metadata.resolve()}\n", permissions=0o400)
        # A bare clone has no index. Populate it while metadata is still
        # host-owned and writable so ``git ls-files`` remains a read-only
        # operation for repository-aware tests.
        indexed = subprocess.run(
            (git_executable, f"--git-dir={metadata}", "read-tree", expected_head_sha),
            env=env,
            capture_output=True,
            text=True,
            timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
            check=False,
        )
        if indexed.returncode != 0:
            raise _HostVerificationBoundaryError("immutable_git_metadata_setup_failed")
        _seal_host_runtime(metadata)
    except _HostVerificationBoundaryError:
        raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _HostVerificationBoundaryError("immutable_git_metadata_snapshot_failed") from exc
    return metadata


def _immutable_host_result(job: BuildTestJob, result: JobResult) -> JobResult:
    """Attach the source proof after the immutable host check returns."""
    return replace(
        result,
        value={
            "head_sha": job.expected_head_sha,
            "immutable_source": True,
            "failure_kind": (
                result.value.get("failure_kind", "runner")
                if isinstance(result.value, dict)
                else "runner"
            ),
            "platform": sys.platform,
            "status": "passed" if result.ok else "failed",
        },
    )
