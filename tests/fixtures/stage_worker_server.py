"""Run one FleetWorker as a standalone process for multi-process stage tests.

A subprocess worker cannot have its publish seams monkeypatched from the test
process, so this harness patches them itself before serving: every publish call
is recorded to ``<state-dir>/publish-log.json`` and made to succeed without
touching a remote. That keeps the test hermetic while still exercising the real
worker socket, journal, and stage-runner path across independent processes.

Usage::

    python stage_worker_server.py --state-dir DIR --workspace-root DIR
        --codex-home DIR --worker-id ID --pool-id ID --host-id ID
        --generation N --capacity N [--allocation-id ID] [--provider PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from hephaestus.fleet import stage_runner
from hephaestus.fleet.worker import FleetWorker
from hephaestus.fleet.worker_cli import serve


def _record(state_dir: Path, name: str, payload: dict[str, Any]) -> None:
    """Append one publish record so a test can count side effects per worker."""
    log = state_dir / "publish-log.json"
    record = {"name": name, "at": time.time(), **payload}
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _fake_provider(state_dir: Path, inner: list[str]) -> list[str]:
    """Wrap the provider command so each invocation is counted in a marker file."""
    marker = state_dir / "provider-calls.jsonl"
    script = (
        "import json,sys,time;"
        f"open({str(marker)!r}, 'a').write(json.dumps({{'at': time.time()}}) + chr(10));"
        f"import subprocess; sys.exit(subprocess.call({inner!r} + sys.argv[1:]))"
    )
    return [sys.executable, "-c", script]


def _git_environment() -> dict[str, str]:
    """Return the inherited environment without Git repository overrides.

    A pre-commit hook exports ``GIT_DIR`` and ``GIT_WORK_TREE`` for the parent
    repository. An inherited value would redirect a ``git -C <worktree>`` read
    at that repository and record the wrong revision.
    """
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _publish(monkeypatch_target: Any, state_dir: Path) -> None:
    """Patch the three publish seams to record and succeed without a remote."""

    def commit(issue: int, worktree: Path, **kwargs: Any) -> str:
        sha = subprocess.check_output(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            text=True,
            env=_git_environment(),
        ).strip()
        _record(state_dir, "commit", {"issue": issue, "worktree": str(worktree), "sha": sha})
        return sha

    def publish(branch: str, head_revision: str, worktree: Path, *, timeout: Any = None) -> None:
        _record(
            state_dir,
            "push",
            {"branch": branch, "head": head_revision, "worktree": str(worktree)},
        )

    def gh_call(arguments: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        _record(state_dir, "gh", {"arguments": list(arguments)})
        return subprocess.CompletedProcess(
            arguments,
            0,
            stdout="https://github.com/HomericIntelligence/Hephaestus/pull/3853\n",
            stderr="",
        )

    stage_runner.commit_if_changes = commit  # type: ignore[attr-defined, assignment]
    stage_runner.publish_branch_if_absent = publish  # type: ignore[attr-defined, assignment]
    stage_runner._gh_call = gh_call  # type: ignore[attr-defined, assignment]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--workspace-root", type=Path, required=True)
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--pool-id", required=True)
    parser.add_argument("--host-id", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--capacity", type=int, required=True)
    parser.add_argument("--allocation-id", default=None)
    parser.add_argument("--provider", type=Path, default=None)
    args = parser.parse_args()

    args.codex_home.mkdir(parents=True, exist_ok=True)
    args.codex_home.chmod(0o700)
    args.workspace_root.mkdir(parents=True, exist_ok=True)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    args.state_dir.chmod(0o700)

    provider = args.provider or (
        Path(__file__).resolve().parents[1] / "fixtures" / "fleet_provider.py"
    )
    provider_command = _fake_provider(args.state_dir, [sys.executable, "-u", str(provider)])

    worker = FleetWorker(
        state_dir=args.state_dir,
        workspace_root=args.workspace_root,
        codex_home=args.codex_home,
        worker_id=args.worker_id,
        pool_id=args.pool_id,
        host_id=args.host_id,
        allocation_id=args.allocation_id,
        generation=args.generation,
        capacity=args.capacity,
        provider_command=provider_command,
    )
    worker.storage_guard = lambda: None
    worker.execution_guard = lambda _session, _active: None
    # The harness worker has no containment supervisor, so the job lease is a
    # fixed fixture value; the real turn path still runs against the provider.
    worker._job_lease = lambda _session: {  # type: ignore[method-assign, assignment]
        "leaseId": f"lease-{args.worker_id}",
        "bindingDigest": "digest",
    }
    _publish(None, args.state_dir)
    worker.start()
    try:
        serve(worker)
    finally:
        worker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
