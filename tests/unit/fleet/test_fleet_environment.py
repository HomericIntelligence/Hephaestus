"""Exercise the shared fleet fixture environment helper."""

from __future__ import annotations

import pytest

from tests.fixtures.fleet_environment import GIT_LOCATION_VARIABLES, git_environment

pytestmark = pytest.mark.precommit


def test_git_environment_removes_only_repository_location_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep identity and configuration variables that CI supplies."""
    for name in GIT_LOCATION_VARIABLES:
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
