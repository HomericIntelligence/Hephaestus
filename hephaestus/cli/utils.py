#!/usr/bin/env python3
"""Enhanced CLI utilities for Hephaestus.

This module provides advanced command line interface utilities including
argument parsing, command registration, and output formatting.

Follows development principles:
- KISS: Simple, focused functions
- DRY: Reusable components
- Modularity: Independent, composable units
"""

import argparse
import json
import logging
import math
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from hephaestus._version_lookup import get_version
from hephaestus.cli.localization import text
from hephaestus.constants import AUTOMATION_LOG_FORMAT, LOG_DATEFMT
from hephaestus.logging.utils import setup_logging
from hephaestus.utils.helpers import get_repo_root

__version__ = get_version()

__all__ = [
    "AGENT_SPEC_HELP",
    "AGENT_SPEC_METAVAR",
    "COMMAND_REGISTRY",
    "DRY_RUN_HELP_CAVEAT",
    "CommandRegistry",
    "add_advise_timeout_arg",
    "add_agent_timeout_arg",
    "add_dry_run_arg",
    "add_follow_up_timeout_arg",
    "add_git_message_timeout_arg",
    "add_github_throttle_args",
    "add_host_verification_pyxis_image_arg",
    "add_json_arg",
    "add_learn_timeout_arg",
    "add_logging_args",
    "add_poll_max_wait_arg",
    "add_role_agent_args",
    "add_version_arg",
    "configure_cli_logging",
    "configure_github_throttle_from_args",
    "confirm_action",
    "create_parser",
    "create_validation_parser",
    "emit_json_status",
    "format_output",
    "format_table",
    "register_command",
    "resolve_repo_root",
]

_JSON_STATUS_RESERVED_FIELDS = frozenset({"status", "exit_code"})
_SUPPORTED_OUTPUT_FORMATS = ("json", "table", "text")
_POSITIVE_TIMEOUT_HELP = (
    " Must be a positive integer; zero does not disable the timeout. "
    "Omit the flag to use the configured default."
)

AGENT_SPEC_METAVAR = "AGENT[:MODEL[:THINKING]]"

AGENT_SPEC_HELP = (
    "Agent selection in <agent>[:<model>[:<thinking>]] format, e.g. "
    "codex:gpt-6-astra:high. Omit to inherit the next selection level."
)


class CommandRegistry:
    """Registry for CLI commands with decorator-based registration."""

    def __init__(self) -> None:
        """Initialize the command registry with an empty commands dict."""
        self.commands: dict[str, dict[str, Any]] = {}

    def register(
        self, name: str, description: str = "", aliases: list[str] | None = None
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a command function via decorator."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            alias_names = list(aliases or [])
            identifiers = (name, *alias_names)
            if len(set(identifiers)) != len(identifiers):
                raise ValueError("command name and aliases must be unique")

            collisions = set(identifiers).intersection(self.commands)
            if collisions:
                names = ", ".join(sorted(collisions))
                raise ValueError(f"command identifiers already registered: {names}")

            command = {
                "function": func,
                "description": description,
                "aliases": alias_names,
            }
            self.commands.update(dict.fromkeys(identifiers, command))

            return func

        return decorator

    def get_command(self, name: str) -> dict[str, Any] | None:
        """Get a registered command info."""
        return self.commands.get(name)


_DEFAULT_CREATE_PARSER_EPILOG = """
Examples:
  %(prog)s command --help     Show help for a specific command
  %(prog)s --version          Show version information
""".strip()


def create_parser(
    prog_name: str | None = "hephaestus",
    *,
    description: str | None = None,
    epilog: str | None = _DEFAULT_CREATE_PARSER_EPILOG,
    usage: str | None = None,
    formatter_class: type[argparse.HelpFormatter] = argparse.RawDescriptionHelpFormatter,
    add_help: bool = True,
) -> argparse.ArgumentParser:
    """Create a standardized argument parser with common options.

    Args:
        prog_name: Program name for the parser
        description: Parser description text
        epilog: Parser epilog text
        usage: Optional usage string override
        formatter_class: Help formatter class
        add_help: Whether to add argparse's default help option

    Returns:
        Configured ArgumentParser instance

    """
    parser = argparse.ArgumentParser(
        prog=prog_name,
        description=text(description) if description is not None else None,
        epilog=text(epilog) if epilog is not None else None,
        usage=text(usage) if usage is not None else None,
        formatter_class=formatter_class,
        add_help=add_help,
    )

    # Add standard options
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    return parser


def add_logging_args(parser: argparse.ArgumentParser) -> None:
    """Add standard logging arguments to parser.

    Args:
        parser: ArgumentParser instance

    """
    logging_group = parser.add_argument_group(text("logging options"))
    logging_group.add_argument(
        "-v", "--verbose", action="store_true", help=text("Enable verbose output")
    )
    logging_group.add_argument(
        "-q", "--quiet", action="store_true", help=text("Suppress informational messages")
    )
    logging_group.add_argument("--log-file", help=text("Log to file instead of stdout"))
    logging_group.add_argument(
        "--log-format",
        choices=("text", "json"),
        default="text",
        help=text("Log record format (default: text; independent of --json output)."),
    )


def add_version_arg(parser: argparse.ArgumentParser) -> None:
    """Add the standard ``--version`` / ``-V`` flag to a CLI parser.

    Every ``hephaestus-*`` console script accepts ``--version`` for version introspection.
    """
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )


def add_json_arg(parser: argparse.ArgumentParser) -> None:
    """Add the standard ``--json`` flag to a CLI parser.

    Every ``hephaestus-*`` console script accepts ``--json`` so output is
    machine-readable for pipelines. Data-returning CLIs emit their structured
    payload via ``format_output(data, "json")``; status-only CLIs should call
    ``emit_json_status()`` to print a minimal ``{"status": ..., "exit_code": ...}``
    envelope on exit.
    """
    parser.add_argument(
        "--json",
        action="store_true",
        help=text("Emit machine-readable JSON output instead of human-readable text"),
    )


def create_validation_parser(
    description: str | None = None,
    *,
    include_repo_root: bool = True,
    prog: str | None = None,
    usage: str | None = None,
    epilog: str | None = None,
    formatter_class: type[argparse.HelpFormatter] = argparse.HelpFormatter,
) -> argparse.ArgumentParser:
    """Create a standardized parser for validation-style CLIs.

    Args:
        description: Parser description text.
        include_repo_root: Whether to add the standard ``--repo-root`` option.
        prog: Optional program name override.
        usage: Optional usage string override.
        epilog: Optional parser epilog text.
        formatter_class: Argparse help formatter class.

    Returns:
        Configured ArgumentParser instance with shared validation flags.

    """
    parser = create_parser(
        prog_name=prog,
        usage=usage,
        description=description,
        epilog=epilog,
        formatter_class=formatter_class,
    )
    if include_repo_root:
        parser.add_argument(
            "--repo-root",
            type=Path,
            default=None,
            help=text("Repository root (default: auto-detect)"),
        )
    add_json_arg(parser)
    return parser


def resolve_repo_root(args: argparse.Namespace) -> Path:
    """Return the explicit CLI repository root or auto-detect it."""
    return args.repo_root if args.repo_root is not None else get_repo_root()


def configure_cli_logging(
    *,
    verbose: bool = False,
    log_format: str = "text",
    quiet: bool = False,
    log_file: str | None = None,
) -> None:
    """Configure standard stderr-safe logging for a ``hephaestus-*`` CLI.

    Centralizes the logging setup boilerplate repeated across
    CLI entry points so the log level and format stay consistent. Use this
    in a CLI ``main()`` instead of configuring root logging directly.

    Args:
        verbose: When True, set the root level to ``DEBUG``; otherwise ``INFO``.
        log_format: ``"text"`` for standard logs or ``"json"`` for structured logs.
        quiet: Use WARNING level, including when verbose is true.
        log_file: File destination. Omit console output when set.

    """
    setup_logging(
        level=logging.WARNING if quiet else logging.DEBUG if verbose else logging.INFO,
        log_file=log_file,
        format_string=AUTOMATION_LOG_FORMAT,
        datefmt=LOG_DATEFMT,
        primary_stream=None if log_file else "stderr",
        json_format=log_format == "json",
    )


DRY_RUN_HELP_CAVEAT = (
    "NOTE: Claude is still invoked, so --dry-run still incurs full "
    "Claude API token cost. It is for correctness rehearsal, not cost preview."
)


def add_dry_run_arg(parser: argparse.ArgumentParser, *, prefix: str | None = None) -> None:
    """Add the standard ``--dry-run`` flag with the canonical help-text contract.

    Every Hephaestus CLI that invokes Claude must surface the same
    contract: GitHub/git mutations are suppressed, but Claude is still called
    and tokens are still spent.

    ``prefix`` is an optional CLI-specific lead-in that names the side-effects
    this particular CLI suppresses (e.g. ``"No review comments posted."``).
    It is placed BEFORE the canonical caveat. If ``prefix`` does not end in
    sentence-terminating punctuation, a period and space are appended so the
    concatenation reads cleanly. The canonical caveat is always appended last
    so it cannot be silently dropped (#772).

    Args:
        parser: ArgumentParser instance to add the flag to
        prefix: Optional CLI-specific description of suppressed side-effects

    """
    if prefix:
        trimmed = prefix.rstrip()
        if trimmed and trimmed[-1] not in ".!?":
            trimmed = trimmed + "."
        help_text = text(
            "%(prefix)s %(caveat)s",
            prefix=text(trimmed),
            caveat=text(DRY_RUN_HELP_CAVEAT),
        )
    else:
        help_text = text(DRY_RUN_HELP_CAVEAT)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=text("%(help)s", help=help_text),
    )


def _finite_float(value: str) -> float:
    """Parse a finite float for CLI configuration flags."""
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            text("expected a finite number, got %(value0)r", value0=value)
        ) from exc
    if not math.isfinite(parsed):
        raise argparse.ArgumentTypeError(
            text("expected a finite number, got %(value0)r", value0=value)
        )
    return parsed


def positive_int(value: str) -> int:
    """Parse a strictly positive integer for timeout CLI options."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            text("expected a positive integer, got %(value0)r", value0=value)
        ) from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(
            text("expected a positive integer, got %(value0)r", value0=value)
        )
    return parsed


_positive_int = positive_int


def _non_negative_float(value: str) -> float:
    """Parse a finite non-negative float."""
    parsed = _finite_float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError(
            text("expected a non-negative number, got %(value0)r", value0=value)
        )
    return parsed


def _positive_float(value: str) -> float:
    """Parse a finite positive float."""
    parsed = _finite_float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError(
            text("expected a positive number, got %(value0)r", value0=value)
        )
    return parsed


def _at_least_one_float(value: str) -> float:
    """Parse a finite float greater than or equal to one."""
    parsed = _finite_float(value)
    if parsed < 1.0:
        raise argparse.ArgumentTypeError(
            text("expected a number >= 1.0, got %(value0)r", value0=value)
        )
    return parsed


def _absolute_path(value: str) -> str:
    """Parse an absolute filesystem path."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise argparse.ArgumentTypeError(
            text("expected an absolute path, got %(value0)r", value0=value)
        )
    return str(path)


def add_github_throttle_args(parser: argparse.ArgumentParser) -> None:
    """Add GitHub global-throttle configuration flags to a CLI parser."""
    group = parser.add_argument_group(text("GitHub throttle options"))
    group.add_argument(
        "--gh-global-rate",
        type=_non_negative_float,
        default=None,
        metavar="FLOAT",
        help=text(
            "Global gh token-bucket refill rate for this machine in calls/sec "
            "(default: half the 5,000/hour account quota, about 0.69). "
            "The throttle waits for the reported GitHub budget reset before "
            "it uses the bucket. Pass 0 to disable the global throttle."
        ),
    )
    group.add_argument(
        "--gh-global-burst",
        type=_at_least_one_float,
        default=30.0,
        metavar="FLOAT",
        help=text("Global gh token-bucket burst size (default: 30.0)."),
    )
    group.add_argument(
        "--gh-throttle-dir",
        type=_absolute_path,
        default=None,
        metavar="PATH",
        help=text(
            "Node-local directory for the cross-process gh throttle state. "
            "The default uses the operating-system runtime directory. "
            "Do not use a shared filesystem."
        ),
    )


def _non_negative_int(value: str) -> int:
    """Parse a non-negative integer."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            text("expected a non-negative integer, got %(value0)r", value0=value)
        ) from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(
            text("expected a non-negative integer, got %(value0)r", value0=value)
        )
    return parsed


def add_github_read_cache_args(parser: argparse.ArgumentParser) -> None:
    """Add GitHub GraphQL read-cache configuration flags to a CLI parser."""
    group = parser.add_argument_group(text("GitHub read-cache options"))
    group.add_argument(
        "--gh-cache-ttl",
        type=_non_negative_int,
        default=0,
        metavar="SECONDS",
        help=text(
            "Read-through cache TTL for GitHub GraphQL reads in seconds "
            "(default: 0, disabled). Pass a positive value to enable the read cache."
        ),
    )
    group.add_argument(
        "--gh-cache-max-entries",
        type=positive_int,
        default=2000,
        metavar="COUNT",
        help=text(
            "Bound on cached read entries in process memory and in the "
            "shared entry-file store (default: 2000)."
        ),
    )
    group.add_argument(
        "--gh-cache-dir",
        default=None,
        metavar="PATH",
        help=text(
            "Directory for shared read-cache entry files. The default is "
            "build/.issue_implementer/gh-read-cache under the repository root."
        ),
    )


def configure_github_throttle_from_args(args: argparse.Namespace) -> None:
    """Apply GitHub global-throttle options parsed from CLI args."""
    from hephaestus.git.gh.rate_limit import (
        DEFAULT_GLOBAL_RATE,
        configure_gh_global_throttle,
    )

    configure_gh_global_throttle(
        # An omitted flag uses the quota-derived default, so the throttle paces
        # below the account budget instead of permitting more than it allows.
        rate=DEFAULT_GLOBAL_RATE if args.gh_global_rate is None else float(args.gh_global_rate),
        burst=float(args.gh_global_burst),
        directory=args.gh_throttle_dir,
    )


def emit_json_status(exit_code: int, message: str | None = None, **extra: Any) -> None:
    """Print a minimal JSON status envelope to stdout.

    Use this in CLIs whose output is just status (e.g. fix/format/install).
    Data-returning CLIs should instead call ``format_output(data, "json")``.

    Args:
        exit_code: The CLI's exit code (0 = ok, non-zero = error).
        message: Optional human-readable summary.
        **extra: Additional fields to merge into the envelope.

    """
    reserved_fields = _JSON_STATUS_RESERVED_FIELDS.intersection(extra)
    if reserved_fields:
        names = ", ".join(sorted(reserved_fields))
        raise ValueError(f"extra fields cannot replace reserved JSON fields: {names}")

    envelope: dict[str, Any] = {
        "status": "ok" if exit_code == 0 else "error",
        "exit_code": exit_code,
    }
    if message is not None:
        envelope["message"] = message
    envelope.update(extra)
    print(json.dumps(envelope))


def confirm_action(prompt: str | None = None, default: bool = False, max_attempts: int = 3) -> bool:
    """Prompt user for confirmation.

    Args:
        prompt: Confirmation prompt
        default: Default response if user just presses Enter
        max_attempts: Maximum number of invalid-input retries before returning default

    Returns:
        User's confirmation decision

    """
    source_prompt = prompt if prompt is not None else "Are you sure?"
    translated_prompt = text(source_prompt)
    choices = "Y/n" if default else "y/N"
    for _ in range(max_attempts):
        try:
            choice = (
                input(text("%(prompt)s [%(choices)s] ", prompt=translated_prompt, choices=choices))
                .strip()
                .lower()
            )
        except KeyboardInterrupt:
            print(text("\nOperation cancelled."))
            sys.exit(1)

        if not choice:
            return default
        elif choice in ["y", "yes"]:
            return True
        elif choice in ["n", "no"]:
            return False
        else:
            print(text("Invalid choice. Please enter '%(yes)s' or '%(no)s'.", yes="y", no="n"))
    return default


def format_table(
    rows: Sequence[Sequence[str]], headers: Sequence[str] | None = None, separator: str = "  "
) -> str:
    """Format data as a pretty table.

    Args:
        rows: Table data rows
        headers: Optional header row
        separator: Column separator

    Returns:
        Formatted table string

    """
    # Combine headers and rows
    all_rows = [headers] if headers else []
    all_rows.extend(rows)

    if not all_rows:
        return ""

    # Normalize ragged rows: pad short rows with "" to the max column count.
    num_cols = max((len(row) for row in all_rows), default=0)
    if num_cols == 0:
        return ""
    normalized = [[str(cell) for cell in row] + [""] * (num_cols - len(row)) for row in all_rows]

    # Calculate column widths from the normalized matrix.
    col_widths = [max(len(row[i]) for row in normalized) for i in range(num_cols)]

    # Format rows
    result = []
    for row_idx, row in enumerate(normalized):
        formatted_row = separator.join(cell.ljust(col_widths[i]) for i, cell in enumerate(row))
        result.append(formatted_row)

        # Add separator line after headers
        if headers and row_idx == 0:
            separator_line = separator.join("-" * width for width in col_widths)
            result.append(separator_line)

    return "\n".join(result)


def format_output(data: Any, format_type: str = "text") -> str:
    """Format output in various formats.

    Args:
        data: Data to format
        format_type: Output format. One of ``"json"``, ``"table"``, or
            ``"text"`` (the default). The match is exact and case-sensitive
            (e.g. ``"JSON"`` is not recognized).
            ``"table"`` applies only when ``data`` is a list or tuple; for any
            other ``data`` type a ``"table"`` request falls back to ``"text"``.

    Returns:
        Formatted string representation

    """
    if format_type not in _SUPPORTED_OUTPUT_FORMATS:
        supported = ", ".join(_SUPPORTED_OUTPUT_FORMATS)
        raise ValueError(f"Unsupported output format {format_type!r}; expected one of: {supported}")

    if format_type == "json":
        return json.dumps(data, indent=2)
    elif format_type == "table" and isinstance(data, (list, tuple)):
        if data and isinstance(data[0], dict):
            # Dict rows to table
            headers = list(data[0].keys()) if data else []
            rows = [[str(row.get(h, "")) for h in headers] for row in data]
            return format_table(rows, headers)
        elif data and isinstance(data[0], (list, tuple)):
            # Already in row format
            return format_table(data)
        else:
            # Simple list
            return "\n".join(str(item) for item in data)
    else:
        # Default text format
        if isinstance(data, (list, tuple)):
            return "\n".join(str(item) for item in data)
        elif isinstance(data, dict):
            lines = []
            for key, value in data.items():
                lines.append(f"{key}: {value}")
            return "\n".join(lines)
        else:
            return str(data)


# Global command registry
COMMAND_REGISTRY = CommandRegistry()


def register_command(
    name: str, description: str = "", aliases: list[str] | None = None
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a CLI command via decorator.

    Args:
        name: Command name
        description: Brief command description
        aliases: Optional command aliases

    """
    return COMMAND_REGISTRY.register(name, description, aliases)


def add_agent_timeout_arg(
    parser: argparse.ArgumentParser,
    *,
    flag: str = "--agent-timeout",
    dest: str = "agent_timeout",
    default: int = 7200,
    help_extra: str = "",
) -> None:
    """Add an optional agent subprocess timeout flag to a CLI parser.

    Args:
        parser: ArgumentParser instance to add the flag to
        flag: The CLI flag name (default: ``--agent-timeout``)
        dest: The argparse destination attribute (default: ``agent_timeout``)
        default: Default timeout value (default: 7200)
        help_extra: Optional extra help text appended after the default note

    """
    timeout_help = text(
        "Agent subprocess timeout in seconds (default: %(default)d).",
        default=default,
    )
    extra_help = text(" %(help)s", help=text(help_extra)) if help_extra else ""
    parser.add_argument(
        flag,
        dest=dest,
        type=_positive_int,
        default=default,
        metavar="SECONDS",
        help=text(
            "%(timeout_help)s%(extra_help)s%(positive_help)s",
            timeout_help=timeout_help,
            extra_help=extra_help,
            positive_help=text(_POSITIVE_TIMEOUT_HELP),
        ),
    )


def add_advise_timeout_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--advise-timeout`` flag to a CLI parser.

    Args:
        parser: ArgumentParser instance to add the flag to

    """
    parser.add_argument(
        "--advise-timeout",
        dest="advise_timeout",
        type=_positive_int,
        default=7200,
        metavar="SECONDS",
        help=text(
            "Timeout for the advise sub-agent in seconds (default: 7200)." + _POSITIVE_TIMEOUT_HELP
        ),
    )


def add_poll_max_wait_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--poll-max-wait`` flag to a CLI parser.

    Args:
        parser: ArgumentParser instance to add the flag to

    """
    parser.add_argument(
        "--poll-max-wait",
        dest="poll_max_wait",
        type=_positive_int,
        default=1200,
        metavar="SECONDS",
        help=text(
            "Max wall-clock seconds to poll CI before backing off (default: 1200)."
            + _POSITIVE_TIMEOUT_HELP
        ),
    )


def add_git_message_timeout_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--git-message-timeout`` flag to a CLI parser.

    Args:
        parser: ArgumentParser instance to add the flag to

    """
    parser.add_argument(
        "--git-message-timeout",
        dest="git_message_timeout",
        type=_positive_int,
        default=1200,
        metavar="SECONDS",
        help=text(
            "Timeout for the lightweight commit/PR message agent (default: 1200)."
            + _POSITIVE_TIMEOUT_HELP
        ),
    )


def add_learn_timeout_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--learn-timeout`` flag to a CLI parser.

    Args:
        parser: ArgumentParser instance to add the flag to

    """
    parser.add_argument(
        "--learn-timeout",
        dest="learn_timeout",
        type=_positive_int,
        default=1200,
        metavar="SECONDS",
        help=text("Timeout for the /learn agent session (default: 1200)." + _POSITIVE_TIMEOUT_HELP),
    )


def add_follow_up_timeout_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--follow-up-timeout`` flag to a CLI parser.

    Args:
        parser: ArgumentParser instance to add the flag to

    """
    parser.add_argument(
        "--follow-up-timeout",
        dest="follow_up_timeout",
        type=_positive_int,
        default=7200,
        metavar="SECONDS",
        help=text(
            "Timeout for the follow-up-issue agent session (default: 7200)."
            + _POSITIVE_TIMEOUT_HELP
        ),
    )


_STAGE_FLAG_SPECS: tuple[tuple[str, str], ...] = (
    ("planner", "PLANNING stage (issue plan production)"),
    ("plan-reviewer", "PLAN_REVIEW stage (plan review)"),
    ("implementer", "IMPLEMENTATION stage (initial implementation)"),
    ("implementation-reviewer", "PR_REVIEW stage (implementation review)"),
    ("merge-wait", "post-merge review-rebase conflict path in the IMPLEMENTATION stage"),
    ("drive-green", "test-fix phase in the IMPLEMENTATION stage"),
)

_CATEGORY_FLAG_SPECS: tuple[tuple[str, str], ...] = (
    ("plan-agent", "plan loop (planner + plan-reviewer)"),
    ("impl-agent", "implementation loop (implementer + implementation-reviewer)"),
    ("cicd-agent", "CI/CD loop (merge-wait + drive-green)"),
)


def add_role_agent_args(parser: argparse.ArgumentParser) -> None:
    """Add the stage-specific and loop-category agent-selection flags.

    Every flag uses the unified ``<agent>[:<model>[:<thinking>]]`` format.
    Stage-specific selection inherits its category flag, then ``--agent``;
    the global ``--agent`` comes from the common automation parser.
    """

    def _add(flag: str, scope: str) -> None:
        parser.add_argument(
            f"--{flag}",
            default=None,
            metavar=AGENT_SPEC_METAVAR,
            help=text("%(scope)s. Inherits the category flag, then --agent.", scope=scope)
            + " "
            + AGENT_SPEC_HELP,
        )

    for flag, scope in _STAGE_FLAG_SPECS:
        _add(flag, f"Agent for the {scope}")
    for flag, scope in _CATEGORY_FLAG_SPECS:
        _add(flag, f"Agent for the {scope}")


def add_host_verification_pyxis_image_arg(parser: argparse.ArgumentParser) -> None:
    """Add the independent Pyxis trust inputs for Linux host checks."""
    parser.add_argument(
        "--host-verification-pyxis-image",
        type=Path,
        default=None,
        metavar="PATH",
        help=text("Owner-only Enroot squashfs path shared with Slurm compute nodes."),
    )
    parser.add_argument(
        "--host-verification-pyxis-quota-root",
        type=Path,
        default=None,
        metavar="PATH",
        help=text("Private maximum-1-GiB filesystem shared with Slurm compute nodes."),
    )
