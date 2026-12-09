"""Shared constants for the Hephaestus package."""

from __future__ import annotations

from pathlib import Path

# Default directories to exclude when scanning files recursively.
# Used across markdown, validation, and other file-traversal utilities.
DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".git",
        "venv",
        "__pycache__",
        ".tox",
        ".venv",
        ".pixi",
        ".pytest_cache",
        ".tmp",
        "dist",
        "build",
        "fixtures",
        ".mypy_cache",
        ".eggs",
    }
)

# Standard log format used across all library-layer logging utilities
# (``logging.utils.setup_logging`` / ``get_logger``). Uses " - " field
# separators. Library code logs with this format.
LOG_FORMAT: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

# Canonical log format for automation/CLI entry points (planner, reviewers,
# ci_driver, implementer, the ``hephaestus-*`` CLIs, ...). The bracketed
# "[LEVEL] name:" layout is more readable for interactive CLI output. Defined
# here as the single source of truth so the format cannot drift across the
# automation and CLI modules (issue #1427). Library code uses ``LOG_FORMAT``;
# automation/CLI entry points use ``AUTOMATION_LOG_FORMAT``.
AUTOMATION_LOG_FORMAT: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

# Shared ``datefmt`` for the automation/CLI ``basicConfig()`` calls that pair
# with ``AUTOMATION_LOG_FORMAT``.
LOG_DATEFMT: str = "%Y-%m-%d %H:%M:%S"

# Base field names included in every JSON log record.
JSON_LOG_FIELDS: tuple[str, ...] = ("timestamp", "level", "logger", "message")

# Canonical transient-failure substrings shared by the resilience and retry
# layers. Both ``subprocess_resilience.TRANSIENT_ERROR_PATTERNS`` and
# ``retry.NETWORK_ERROR_KEYWORDS`` derive from this core so the overlapping
# signals cannot drift (see issue #1205). Each consumer adds its own
# layer-specific extras on top: the retry layer additionally treats
# rate-limit/throttle signals as retryable, which the resilience layer
# intentionally does NOT retry (rate-limit passthrough is handled by callers).
TRANSIENT_ERROR_CORE: frozenset[str] = frozenset(
    {
        "connection",
        "timed out",
        "temporary failure",
        "could not resolve",
        "network unreachable",
        "503",
        "502",
        "504",
    }
)

AGENT_IMPL_TIMEOUT: int = 7200
AGENT_REVIEW_TIMEOUT: int = 3600
AGENT_PLAN_TIMEOUT: int = 1800
# Provider-specific planner budget. OpenCode agents plan with their configured
# default model and need a longer read-only exploration budget than Claude or
# Codex. A measured run finished one plan in about 46 minutes, which exceeds
# the default 1800 s budget and its 1.5x adaptive retry.
AGENT_PLAN_TIMEOUT_BY_PROVIDER: dict[str, int] = {
    "opencode": 7200,
    "opencode2": 7200,
}
# One plan-review verdict clarification re-ask. A clarification classifies
# a review that already exists, so it does not need the primary budget.
AGENT_PLAN_REVIEW_CLARIFICATION_TIMEOUT: int = 300
AGENT_LEARN_TIMEOUT: int = 1800
AGENT_GIT_TIMEOUT: int = 30
AGENT_CLONE_TIMEOUT: int = 120
AGENT_AUTH_STATUS_TIMEOUT: int = 10
AGENT_REBASE_TIMEOUT: int = 2400
DIFF_COLLECT_TIMEOUT: int = 60
PRE_PR_TEST_TIMEOUT: int = 600
# Periodic progress and lane checkpoint interval for implementer turns.
# Dispatch and timeout checkpoints always apply. The value zero disables
# periodic snapshots and progress events; a positive value selects their interval.
IMPLEMENTER_CHECKPOINT_INTERVAL_S: int = 0
# Agent-phase liveness has a fixed cadence independent of optional checkpoints.
AGENT_HEARTBEAT_INTERVAL_S: float = 60.0

# Marker file that identifies the repo root in a dev checkout.
_REPO_ROOT_MARKER = "pyproject.toml"


def agent_impl_timeout() -> int:
    """Return the implementation-agent timeout in seconds."""
    return AGENT_IMPL_TIMEOUT


def agent_review_timeout() -> int:
    """Return the review-agent timeout in seconds."""
    return AGENT_REVIEW_TIMEOUT


def planner_timeout_for_provider(agent: str) -> int:
    """Return the default planner budget for one provider.

    Args:
        agent: Provider name such as ``claude`` or ``opencode2``.

    Returns:
        The provider-specific planner timeout in seconds, or
        :data:`AGENT_PLAN_TIMEOUT` when the provider has no override.

    """
    return AGENT_PLAN_TIMEOUT_BY_PROVIDER.get(agent, AGENT_PLAN_TIMEOUT)


def agent_plan_timeout() -> int:
    """Return the planning-agent timeout in seconds."""
    return AGENT_PLAN_TIMEOUT


def agent_learn_timeout() -> int:
    """Return the learn-agent timeout in seconds."""
    return AGENT_LEARN_TIMEOUT


def agent_git_timeout() -> int:
    """Return the timeout for short agent-adjacent git commands in seconds."""
    return AGENT_GIT_TIMEOUT


def agent_clone_timeout() -> int:
    """Return the timeout for Mnemosyne clone setup in seconds."""
    return AGENT_CLONE_TIMEOUT


def agent_auth_status_timeout() -> int:
    """Return the timeout for agent authentication status probes in seconds."""
    return AGENT_AUTH_STATUS_TIMEOUT


def agent_rebase_timeout() -> int:
    """Return the timeout for direct-agent rebase/conflict work in seconds."""
    return AGENT_REBASE_TIMEOUT


def diff_collect_timeout() -> int:
    """Return the timeout for implementation-review diff collection in seconds."""
    return DIFF_COLLECT_TIMEOUT


def pre_pr_test_timeout() -> int:
    """Return the timeout for the optional pre-PR test gate in seconds."""
    return PRE_PR_TEST_TIMEOUT


def repo_root() -> Path:
    """Resolve the Hephaestus repo root.

    Walk upward from this module's ``__file__`` until a directory containing
    ``pyproject.toml`` is found.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / _REPO_ROOT_MARKER).is_file():
            return parent
    raise RuntimeError(f"Could not locate repo root: no {_REPO_ROOT_MARKER} above {here}.")


def scripts_dir() -> Path:
    """Return the repo's top-level ``scripts/`` directory."""
    return repo_root() / "scripts"
