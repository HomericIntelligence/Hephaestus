"""Regression coverage for bot-authored Dependabot identities (#3875).

GitHub moved the Dependabot app actor from ``dependabot[bot]`` to
``app/dependabot``. The pr-policy job must recognize BOTH identities in both
the pull_request and the merge_group evaluation, while human contributors keep
the same Closes / DCO checks. This file exercises the canonical recognition
helper and asserts the workflow wiring that calls it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from hephaestus.ci.bot_identity import is_dependabot_bot_login

REPO_ROOT = Path(__file__).resolve().parents[3]
REQUIRED_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "_required.yml"
HELPER_SCRIPT = REPO_ROOT / "hephaestus" / "ci" / "bot_identity.py"
HELPER_RELATIVE = "policy-base/hephaestus/ci/bot_identity.py"


def _load_workflow(path: Path) -> dict[str, Any]:
    """Load workflow YAML without YAML 1.1 coercing the ``on`` key to true."""
    return cast(
        dict[str, Any],
        yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader),
    )


def _pr_policy_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    steps = workflow["jobs"]["pr-policy"]["steps"]
    return cast(list[dict[str, Any]], steps)


class TestRecognizingBotIdentities:
    """Both Dependabot identities are recognized; human and impostor logins are not."""

    @pytest.mark.parametrize("login", ["dependabot[bot]", "app/dependabot"])
    def test_both_dependabot_identities_are_recognized(self, login: str) -> None:
        assert is_dependabot_bot_login(login) is True

    @pytest.mark.parametrize(
        "login",
        [
            "",
            "dependabot",
            "dependabot[bot",
            "app/dependabot[bot]",
            "micah.villmow",
            "github-actions[bot]",
        ],
    )
    def test_human_and_impostor_logins_are_rejected(self, login: str) -> None:
        assert is_dependabot_bot_login(login) is False

    def test_whitespace_is_stripped_before_comparison(self) -> None:
        assert is_dependabot_bot_login("  app/dependabot  ") is True

    def test_non_string_values_are_rejected(self) -> None:
        for value in (None, 0, 42, ["app/dependabot"], {"login": "app/dependabot"}):
            assert is_dependabot_bot_login(value) is False


class TestCliHelper:
    """The CLI contract the workflow invokes: exit 0/1, no output on success."""

    def _run(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(HELPER_SCRIPT), *args],
            capture_output=True,
            text=True,
            input=stdin,
            check=False,
        )

    @pytest.mark.parametrize("login", ["dependabot[bot]", "app/dependabot"])
    def test_argument_recognizes_both_identities(self, login: str) -> None:
        result = self._run(login)
        assert result.returncode == 0
        assert result.stdout == ""

    def test_argument_rejects_human_login(self) -> None:
        result = self._run("micah.villmow")
        assert result.returncode == 1

    def test_stdin_recognizes_both_identities(self) -> None:
        for login in ("dependabot[bot]", "app/dependabot"):
            result = self._run("-", stdin=login)
            assert result.returncode == 0

    def test_stdin_rejects_human_login(self) -> None:
        result = self._run("-", stdin="micah.villmow\n")
        assert result.returncode == 1

    @pytest.mark.parametrize("flag", ["--help", "-h"])
    def test_help_exits_usage_error_never_recognizes(self, flag: str) -> None:
        result = self._run(flag)
        assert result.returncode == 2
        assert result.returncode != 0
        assert "bot_identity" in result.stdout

    def test_help_with_human_login_is_still_usage_error(self) -> None:
        result = self._run("--help", "micah.villmow")
        assert result.returncode == 2

    def test_recognized_identities_are_still_exit_zero(self) -> None:
        for login in ("dependabot[bot]", "app/dependabot"):
            result = self._run(login)
            assert result.returncode == 0


class TestWorkflowWiring:
    """The pr-policy job routes both evaluation paths through the helper.

    Regression contract for the stale hard-coded ``dependabot[bot]``
    comparison (#3875): every identity-recognition spot must invoke the
    canonical helper, and no run script may compare against the literal.
    """

    @pytest.fixture
    def workflow(self) -> dict[str, Any]:
        return _load_workflow(REQUIRED_WORKFLOW)

    @pytest.fixture
    def steps_by_name(self, workflow: dict[str, Any]) -> dict[str, str]:
        return {
            step.get("name", ""): str(step.get("run", ""))
            for step in _pr_policy_steps(workflow)
            if isinstance(step, dict)
        }

    def test_merge_group_revalidation_uses_helper(self, steps_by_name: dict[str, str]) -> None:
        run = steps_by_name["Revalidate source PR policy"]
        assert HELPER_RELATIVE in run
        assert '"$author"' in run
        assert "dependabot[bot]" not in run
        assert "app/dependabot" not in run

    def test_pull_request_closes_check_uses_helper(self, steps_by_name: dict[str, str]) -> None:
        run = steps_by_name["Check 1: PR body contains 'Closes #N'"]
        assert HELPER_RELATIVE in run
        assert '"$PR_AUTHOR"' in run
        assert "dependabot[bot]" not in run
        assert "app/dependabot" not in run

    def test_pull_request_dco_check_uses_helper(self, steps_by_name: dict[str, str]) -> None:
        run = steps_by_name["Check 3: every commit carries a DCO Signed-off-by trailer"]
        assert HELPER_RELATIVE in run
        assert '"$PR_AUTHOR"' in run
        assert "dependabot[bot]" not in run
        assert "app/dependabot" not in run

    def test_helper_is_invoked_exactly_once_per_evaluation_path(
        self, workflow: dict[str, Any]
    ) -> None:
        text = "\n".join(str(step.get("run", "")) for step in _pr_policy_steps(workflow))
        assert text.count(HELPER_RELATIVE) == 3

    def test_helper_module_is_present_in_checkout(self) -> None:
        assert HELPER_SCRIPT.is_file()
