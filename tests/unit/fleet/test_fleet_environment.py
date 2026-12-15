"""Exercise the shared fleet fixture environment helper.

The helper removes Git repository-location overrides before a fixture runs a
Git read. This test also runs the production ``run_git`` helper with that
environment, so the filter is proven against a real repository read.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hephaestus.utils.git import run_git
from tests.fixtures.fleet_environment import GIT_LOCATION_VARIABLES, git_environment

pytestmark = pytest.mark.precommit


def _git(cwd: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *arguments],
        text=True,
        timeout=30,
        env=git_environment(),
    ).strip()


def _repository(root: Path, name: str) -> str:
    """Create one isolated repository and return its base revision."""
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.invalid")
    _git(root, "config", "commit.gpgSign", "false")
    _git(root, "config", "core.hooksPath", "/dev/null")
    (root / "name.txt").write_text(name)
    _git(root, "add", "name.txt")
    _git(root, "commit", "-m", f"test: create {name} revision")
    return _git(root, "rev-parse", "HEAD")


def test_git_environment_removes_location_overrides_and_reads_the_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parent-repository hook cannot redirect a production Git read."""
    parent = tmp_path / "parent"
    worktree = tmp_path / "worktree"
    parent_head = _repository(parent, "parent")
    worktree_head = _repository(worktree, "worktree")
    assert parent_head != worktree_head

    monkeypatch.setenv("GIT_DIR", str(parent / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(parent))
    monkeypatch.setenv("GIT_INDEX_FILE", str(parent / ".git" / "index"))
    redirected_environment = {
        **git_environment(),
        "GIT_DIR": str(parent / ".git"),
        "GIT_WORK_TREE": str(parent),
        "GIT_INDEX_FILE": str(parent / ".git" / "index"),
    }
    redirected = subprocess.check_output(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"],
        text=True,
        timeout=30,
        env=redirected_environment,
    ).strip()
    assert redirected == parent_head
    for name in GIT_LOCATION_VARIABLES - {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}:
        monkeypatch.setenv(name, f"/private/{name}")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Fixture")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "fixture@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/private/gitconfig")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -F /private/config")

    environment = git_environment()

    for name in GIT_LOCATION_VARIABLES:
        assert name not in environment
    assert environment["GIT_AUTHOR_NAME"] == "Fixture"
    assert environment["GIT_COMMITTER_EMAIL"] == "fixture@example.invalid"
    assert environment["GIT_CONFIG_GLOBAL"] == "/private/gitconfig"
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_SSH_COMMAND"] == "ssh -F /private/config"
    # The production helper with the filtered environment reads the worktree.
    read = run_git(["rev-parse", "HEAD"], cwd=worktree, env=environment)
    assert read.stdout.strip() == worktree_head
