"""Parse current queue commands and build one pipeline configuration."""

from __future__ import annotations

import argparse
import logging
import math
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import cast

from hephaestus._version_lookup import get_version
from hephaestus.agents.catalog import UnsupportedAgentError
from hephaestus.agents.runtime import resolve_agent
from hephaestus.agents.selection import AgentSpec, parse_agent_spec
from hephaestus.automation._review_utils import build_automation_parser
from hephaestus.automation.event_log_io import (
    EventLogCandidate,
    event_log_io_supported,
    open_event_log_handle,
)
from hephaestus.automation.event_log_retention import (
    DEFAULT_EVENT_LOG_RETENTION_COUNT,
    DEFAULT_EVENT_LOG_RETENTION_DAYS,
    DEFAULT_EVENT_LOG_ROTATE_BYTES,
    DEFAULT_EVENT_LOG_ROTATE_COUNT,
    delete_run_event_log_files,
    event_log_lifecycle,
)
from hephaestus.automation.github_api import configure_github_read_cache_from_args, gh_call
from hephaestus.automation.loop_repo_manager import _detect_cwd_repo, _iter_gh_repos
from hephaestus.automation.models import DEFAULT_WORKER_COUNT
from hephaestus.automation.panels import build_panels
from hephaestus.automation.pipeline.coordinator_types import (
    PipelineConfig,
    PromptCatalogPreflightError,
)
from hephaestus.automation.pipeline.host_verification_pyxis import (
    DEFAULT_HOST_VERIFICATION_PYXIS_IMAGE,
)
from hephaestus.automation.pipeline.routing import ROUTES, PipelineScope, StageName
from hephaestus.automation.podman_machine_supervisor import (
    PodmanMachineError,
    prepare_podman_machine,
    validate_podman_machine_name,
)
from hephaestus.automation.role_selection import resolve_role_agents
from hephaestus.cli.localization import text
from hephaestus.cli.utils import (
    AGENT_SPEC_HELP,
    AGENT_SPEC_METAVAR,
    add_github_read_cache_args,
    add_host_verification_pyxis_image_arg,
    add_role_agent_args,
    configure_cli_logging,
    configure_github_throttle_from_args,
    emit_json_status,
)
from hephaestus.config.child_environments import build_check_only_git_env
from hephaestus.config.paths import resolve_projects_dir
from hephaestus.constants import (
    AGENT_IMPL_TIMEOUT,
    AGENT_REVIEW_TIMEOUT,
    IMPLEMENTER_CHECKPOINT_INTERVAL_S,
    planner_timeout_for_provider,
)
from hephaestus.git.gh.rate_limit import node_local_runtime_candidates
from hephaestus.utils.git import _is_full_commit_sha, run_git
from hephaestus.utils.helpers import get_repo_root

LOG = logging.getLogger(__name__)
_ORG_AUTODETECT = object()
_PIPELINE_DIAGNOSTICS_DIR = ".hephaestus-diagnostics"
MAIN_STAGES = tuple(
    stage for stage in ROUTES if stage not in {StageName.LEARNING, StageName.FINISHED}
)
_STAGE_SLOTS: dict[StageName, tuple[str, ...]] = {
    StageName.PLANNING: ("planner", "plan-reviewer"),
    StageName.PLAN_REVIEW: ("planner", "plan-reviewer"),
    StageName.IMPLEMENTATION: ("implementer", "merge-wait", "drive-green"),
    StageName.PR_REVIEW: ("implementation-reviewer",),
    StageName.MERGE_WAIT: (),
}


_PROFILES = {
    "full": ("hephaestus-automation-loop", MAIN_STAGES),
    "planning": ("hephaestus-plan-issues", (StageName.PLANNING, StageName.PLAN_REVIEW)),
    "implementation": (
        "hephaestus-implement-issues",
        (StageName.IMPLEMENTATION, StageName.PR_REVIEW, StageName.MERGE_WAIT),
    ),
    "review": ("hephaestus-review-prs", (StageName.PR_REVIEW,)),
}


class _PipelineCliError(SystemExit):
    """Carry separate human and machine forms of one startup failure."""

    def __init__(self, source: str, /, **values: object) -> None:
        """Build localized display text and stable JSON text."""
        self.json_message = source % values
        super().__init__(text(source, **values))


def _source_revision(source_root: Path | None = None) -> str | None:
    """Return the exact revision of an editable source checkout, if available."""
    source_root = source_root or Path(__file__).resolve().parents[2]
    if not (source_root / ".git").exists():
        return None
    try:
        revision = run_git(
            ["rev-parse", "--verify", "HEAD"],
            cwd=source_root,
            timeout=10,
            log_on_error=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return revision if _is_full_commit_sha(revision) else None


def _parse_repo_list(value: str) -> list[str]:
    """Split a comma-separated repo list, stripping whitespace and empties.

    Example: ``"foo, bar,baz"`` → ``["foo", "bar", "baz"]``. Empty input
    returns an empty list, which the caller treats as "user didn't pass
    --repos".
    """
    return [s.strip() for s in value.split(",") if s.strip()]


def _parse_bounded_int(minimum: int, noun: str) -> Callable[[str], int]:
    """Build a CLI parser for integers at or above ``minimum``.

    ``noun`` keeps the rendered error text of each bounded setting unchanged.
    """

    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                text("expected a %(noun)s integer, got %(value)r", noun=noun, value=value)
            ) from exc
        if number < minimum:
            raise argparse.ArgumentTypeError(
                text("expected a %(noun)s integer, got %(number)d", noun=noun, number=number)
            )
        return number

    return parse


_parse_positive_int = _parse_bounded_int(1, "positive")
_parse_non_negative_int = _parse_bounded_int(0, "non-negative")


def _parse_finite_float(value: str) -> float:
    """Parse a finite floating-point CLI value."""
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            text("expected a number, got %(value)r", value=value)
        ) from exc
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError(
            text("expected a finite number, got %(value)r", value=value)
        )
    return number


def _parse_positive_float(value: str) -> float:
    """Parse a finite floating-point value greater than zero."""
    number = _parse_finite_float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(
            text("expected a positive number, got %(number)s", number=number)
        )
    return number


def _parse_non_negative_float(value: str) -> float:
    """Parse a finite floating-point value greater than or equal to zero."""
    number = _parse_finite_float(value)
    if number < 0:
        raise argparse.ArgumentTypeError(
            text("expected a non-negative number, got %(number)s", number=number)
        )
    return number


def _parse_podman_machine_name(value: str) -> str:
    """Parse one valid Podman machine name."""
    try:
        validate_podman_machine_name(value)
    except PodmanMachineError as exc:
        raise argparse.ArgumentTypeError(text("Invalid Podman machine name.")) from exc
    return value


def _parse_positive_int_list(value: str, label: str) -> list[int]:
    """Split a comma-separated list into positive integers."""
    numbers: list[int] = []
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            number = int(item)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                text(
                    "expected comma-separated %(label)s numbers, got %(item)r",
                    label=label,
                    item=item,
                )
            ) from exc
        if number <= 0:
            raise argparse.ArgumentTypeError(
                text(
                    "%(label)s numbers must be positive integers, got %(number)d",
                    label=label,
                    number=number,
                )
            )
        numbers.append(number)
    return numbers


def _parse_issue_list(value: str) -> list[int]:
    """Split a comma-separated issue list into positive integers."""
    return _parse_positive_int_list(value, "issue")


def _parse_pr_list(value: str) -> list[int]:
    """Split a comma-separated PR list into positive integers."""
    return _parse_positive_int_list(value, "PR")


def _parse_metrics_port(value: str) -> int:
    """Parse a TCP port while rejecting values outside the socket range."""
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            text("metrics port must be an integer, got %(value)r", value=value)
        ) from exc
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(text("metrics port must be in 0..65535"))
    return port


def _absolute_path(value: str) -> Path:
    """Parse one absolute filesystem path."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise argparse.ArgumentTypeError(
            text("expected an absolute path, got %(value)r", value=value)
        )
    return path


def _pipeline_event_log_path(
    projects_dir: Path,
    repos: list[str],
    *,
    has_repo_source: bool = False,
    diagnostics_dir: Path | None = None,
) -> Path | None:
    """Return the default diagnostic event-log path for a loop invocation.

    The coordinator writes ``run_start`` before repo discovery. Keeping the
    log in a node-local runtime directory prevents registered worktrees and
    repository clone destinations from containing pre-intake files, and keeps
    the run lock off shared storage. Do not use a candidate below the projects
    root or in a Git worktree.
    """
    candidates = _pipeline_event_log_candidates(
        projects_dir,
        repos,
        has_repo_source=has_repo_source,
        diagnostics_dir=diagnostics_dir,
    )
    return _select_pipeline_event_log_path(candidates)


def _pipeline_event_log_candidates(
    projects_dir: Path,
    repos: list[str],
    *,
    has_repo_source: bool = False,
    diagnostics_dir: Path | None = None,
) -> tuple[EventLogCandidate, ...]:
    """Return safe event-log candidates in preferred order."""
    if not repos and not has_repo_source:
        return ()
    if not event_log_io_supported():
        LOG.warning("The host cannot provide secure event logging; event logging is disabled")
        return ()

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    name = f"pipeline-events-{stamp}-{os.getpid()}.jsonl"
    candidates: list[EventLogCandidate] = []
    for root, private_root in _diagnostics_root_candidates(diagnostics_dir):
        diagnostics_root = root / _PIPELINE_DIAGNOSTICS_DIR / projects_dir.name
        if _is_safe_pipeline_diagnostics_dir(diagnostics_root, projects_dir):
            shared = _is_shared_diagnostics_root(root)
            if shared:
                LOG.warning(
                    "Event-log root %s is not provably node-local; the run takes no file "
                    "lock there. Use --diagnostics-dir with a node-local directory to keep "
                    "the flock posture.",
                    root,
                )
            candidates.append(
                EventLogCandidate(
                    path=diagnostics_root / name,
                    private_root=private_root,
                    exclusive_claim=shared,
                )
            )
        else:
            LOG.warning(
                "Event-log directory %s is below the projects root or in a Git worktree; "
                "use --diagnostics-dir to select another node-local directory",
                diagnostics_root,
            )
    if not candidates:
        LOG.warning("No safe event-log path is available; event logging is disabled")
    return tuple(candidates)


def _select_pipeline_event_log_path(
    candidates: tuple[EventLogCandidate, ...],
) -> Path | None:
    """Return the first candidate that supports a private probe write."""
    for candidate in candidates:
        try:
            with open_event_log_handle(candidate) as handle:
                handle.probe_write()
        except (OSError, RuntimeError):
            continue
        return candidate.path
    if candidates:
        LOG.warning("No safe, usable event-log path is available; event logging is disabled")
    return None


def _diagnostics_root_candidates(
    diagnostics_dir: Path | None,
) -> list[tuple[Path, Path]]:
    """Return ``(root, private_root)`` pairs in preference order.

    An explicit ``--diagnostics-dir`` replaces the default roots. Otherwise the
    roots are node-local runtime directories. Each default root gets a per-user
    ``hephaestus-<uid>`` namespace that the event-log opener creates private.
    """
    get_effective_uid = getattr(os, "geteuid", None)
    if not callable(get_effective_uid):
        return []
    effective_uid = int(get_effective_uid())
    if diagnostics_dir is not None:
        return [(diagnostics_dir, diagnostics_dir)]
    roots: list[tuple[Path, Path]] = []
    for root in _node_local_runtime_candidates():
        namespace = root / f"hephaestus-{effective_uid}"
        roots.append((namespace, namespace))
    return roots


def _node_local_runtime_candidates() -> list[Path]:
    """Return node-local runtime roots in preference order.

    The library owns the operating-system runtime locations and the one
    ambient environment read. Automation receives the typed result, so it does
    not read an ambient environment variable itself.
    """
    return node_local_runtime_candidates()


_LINUX_LOCAL_FILESYSTEMS = frozenset(
    {
        "btrfs",
        "ext2",
        "ext3",
        "ext4",
        "f2fs",
        "overlay",
        "overlayfs",
        "ramfs",
        "tmpfs",
        "virtiofs",
        "xfs",
    }
)


def _decode_mountinfo_path(value: str) -> str:
    """Decode the octal path escapes used by Linux ``mountinfo`` records."""
    decoded: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == "\\" and len(value) >= index + 4:
            try:
                decoded.append(chr(int(value[index + 1 : index + 4], 8)))
            except ValueError:
                decoded.append(value[index])
                index += 1
                continue
            index += 4
            continue
        decoded.append(value[index])
        index += 1
    return "".join(decoded)


def _linux_filesystem_type(path: Path) -> str:
    """Return the filesystem type that contains ``path``."""
    absolute_path = Path(os.path.abspath(path))
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError("Unable to read /proc/self/mountinfo") from exc

    selected: tuple[int, str] | None = None
    for line in mountinfo.splitlines():
        before_separator, separator, after_separator = line.partition(" - ")
        fields = before_separator.split()
        filesystem_fields = after_separator.split()
        if not separator or len(fields) < 5 or not filesystem_fields:
            continue
        mount_path = Path(_decode_mountinfo_path(fields[4]))
        try:
            absolute_path.relative_to(mount_path)
        except ValueError:
            continue
        candidate = (len(mount_path.parts), filesystem_fields[0])
        if selected is None or candidate[0] > selected[0]:
            selected = candidate
    if selected is None:
        raise OSError("Unable to match the path to a mount record")
    return selected[1]


def _is_shared_diagnostics_root(root: Path) -> bool:
    """Return whether ``root`` cannot be proven node-local.

    A node-local root keeps the flock posture. Any other result uses the
    exclusive-create posture and takes no lock. macOS and a failed mount probe
    therefore fail closed.
    """
    if not sys.platform.startswith("linux"):
        return True
    try:
        filesystem = _linux_filesystem_type(root)
    except OSError:
        return True
    return filesystem not in _LINUX_LOCAL_FILESYSTEMS


def _is_safe_pipeline_diagnostics_dir(path: Path, projects_dir: Path) -> bool:
    """Return whether diagnostics cannot occupy a repo-intake destination."""
    try:
        resolved = path.resolve()
        resolved_projects_dir = projects_dir.resolve()
    except (OSError, RuntimeError):
        return False
    if resolved == resolved_projects_dir or resolved_projects_dir in resolved.parents:
        return False
    return not _has_git_worktree_ancestor(resolved)


def _has_git_worktree_ancestor(path: Path) -> bool:
    """Return whether Git reports the path inside a worktree.

    A stray or broken ``.git`` entry in a parent directory is not a worktree.
    Ask Git, and treat an inconclusive answer as "not a worktree" so a host
    layout never removes the only available diagnostics directory. The probe
    never creates a directory, because the caller owns the mode of every
    directory it creates.
    """
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=probe,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=build_check_only_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as error:
        LOG.warning(
            "git worktree probe failed for %s (%s); treating the path as outside a "
            "worktree. Install git or set --state-dir to a path outside every checkout "
            "when this host keeps its diagnostics elsewhere.",
            probe,
            error,
        )
        return False
    return completed.returncode == 0 and bool(completed.stdout.strip())


def _preflight_token_scopes(org: str, probe_repo: str, *, timeout: int = 120) -> None:
    """Verify the gh token can read ``org/probe_repo`` before dispatch."""
    try:
        out = gh_call(
            [
                "api",
                "-H",
                "Accept: application/vnd.github+json",
                f"/repos/{org}/{probe_repo}",
                "--jq",
                ".permissions",
            ],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise _PipelineCliError(
            "ERROR: `gh` token preflight for %(org)s/%(repo)s timed out after %(timeout)s s.",
            org=org,
            repo=probe_repo,
            timeout=exc.timeout,
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        if "HTTP 404" in detail:
            raise _PipelineCliError(
                "ERROR: GitHub returned HTTP 404 for %(org)s/%(repo)s.\n"
                "  GitHub cannot confirm whether the repository exists.\n"
                "  Confirm that the repository name is correct and that the current account "
                "has access.\n"
                "  Repository check: gh repo view %(org)s/%(repo)s\n"
                "  Authentication check: gh auth status\n"
                "  GitHub response: %(detail)s",
                org=org,
                repo=probe_repo,
                detail=detail,
            ) from exc
        raise _PipelineCliError(
            "ERROR: `gh` cannot read %(org)s/%(repo)s with the current token.\n"
            "  %(detail)s\n"
            "  Required scopes: repo (classic) OR Issues+PRs+Contents Read & Write "
            "(fine-grained).\n"
            "  Check with: gh auth status",
            org=org,
            repo=probe_repo,
            detail=detail,
        ) from exc
    except (RuntimeError, OSError) as exc:
        raise _PipelineCliError(
            "ERROR: `gh` token preflight for %(org)s/%(repo)s failed: %(error)s",
            org=org,
            repo=probe_repo,
            error=exc,
        ) from exc
    if out.stdout.strip() in {"null", "{}"}:
        LOG.warning(
            "Token permissions on %s/%s are empty; PR/issue writes will fail.",
            org,
            probe_repo,
        )


def _setup_logging(
    verbose: bool,
    log_format: str = "text",
    *,
    quiet: bool = False,
    log_file: str | None = None,
) -> None:
    try:
        configure_cli_logging(
            verbose=verbose,
            log_format=log_format,
            quiet=quiet,
            log_file=log_file,
        )
    except OSError as exc:
        raise _PipelineCliError(
            "Cannot open log file %(path)r: %(error)s. Check the parent directory and permissions.",
            path=log_file,
            error=exc,
        ) from exc


def _resolve_org_and_repos(
    args: argparse.Namespace,
) -> tuple[str, list[str], str | None]:
    """Resolve ``(org, repos, error_message)`` from CLI args + cwd detection.

    Precedence:
      1. ``--repos`` given → use it; org from cwd (preferred) or ``--org NAME``.
      2. ``--org NAME`` (explicit) → stream non-fork repos in NAME.
      3. ``--org`` (no arg) → detect org from cwd; stream non-fork repos.
      4. (no flags) → use only the cwd repo + its org.

    Returns ``("", [], "<reason>")`` on error so ``main()`` can log and exit.
    """
    # Branch 1: explicit --repos
    if args.repos:
        if (args.issues or args.prs) and len(args.repos) != 1:
            return (
                "",
                [],
                "--issues/--prs require exactly one repository via --repos REPO.",
            )
        detected_org, _ = _detect_cwd_repo(metadata_timeout=args.metadata_timeout)
        explicit_org = args.org if isinstance(args.org, str) else None
        org = explicit_org or detected_org
        if not org:
            return (
                "",
                [],
                "--repos requires being run inside a github.com repo or passing --org NAME.",
            )
        return (org, list(args.repos), None)

    # Branches 2 + 3: --org variants
    if args.org is not None:
        if args.org is _ORG_AUTODETECT:
            detected_org, _ = _detect_cwd_repo(metadata_timeout=args.metadata_timeout)
            if not detected_org:
                return (
                    "",
                    [],
                    "--org with no argument requires being run inside a github.com repo.",
                )
            org = detected_org
        else:
            org = args.org
        # The coordinator owns a resettable, paged source for an org-wide
        # run. Do not enumerate every repository here merely to construct the
        # pipeline configuration; that would recreate the eager O(org) spill
        # this wrapper is meant to avoid.
        if not args.issues and not args.prs:
            LOG.info("Streaming repositories in %s through the bounded pipeline source ...", org)
            return (org, [], None)

        # Issue and PR numbers are repository-local.  Refuse the ambiguous
        # combination instead of materializing an entire organization and
        # silently choosing its first repository as the direct-scope target.
        return (
            org,
            [],
            "--org with --issues/--prs requires exactly one --repos REPO scope.",
        )

    # Branch 4: no flags — default to cwd repo
    detected_org, detected_repo = _detect_cwd_repo(metadata_timeout=args.metadata_timeout)
    if not (detected_org and detected_repo):
        return (
            "",
            [],
            "No repo specified and cwd is not a github.com repo. "
            "Pass --repos foo,bar or --org [NAME].",
        )
    LOG.info("Defaulting to current repo: %s/%s", detected_org, detected_repo)
    return (detected_org, [detected_repo], None)


def _current_checkout_repo_roots(
    args: argparse.Namespace, org: str, repos: list[str], projects_dir: Path
) -> dict[str, Path]:
    """Return an explicit root only for an eligible noncanonical cwd checkout.

    A user-supplied projects root (either the CLI flag or a valid
    ``--projects-dir``) is an authoritative request to use conventional
    ``projects_dir / repo`` locations.  The automatic exception exists solely
    for running the loop from a differently named checkout, such as a swarm
    worktree.  Automation's own ``build/.worktrees/issue-N`` checkouts are
    already represented by the conventional base checkout and remain so.
    """
    if args.projects_dir is not None:
        return {}

    detected_org, detected_repo = _detect_cwd_repo(metadata_timeout=args.metadata_timeout)
    if not detected_repo or not detected_org or detected_org.casefold() != org.casefold():
        return {}

    repo = next((name for name in repos if name.casefold() == detected_repo.casefold()), None)
    if repo is None:
        return {}

    checkout = get_repo_root()
    conventional_root = projects_dir / repo
    if checkout == conventional_root:
        return {}

    # An automation issue worktree always has the structural form
    # ``<base checkout>/build/.worktrees/<issue>``.  Do not assume that the
    # base checkout has the conventional ``projects_dir / repo`` name: swarm
    # and manually renamed checkouts are valid.  In that noncanonical case the
    # base checkout itself is the explicit root; using the issue worktree here
    # would make a later implementation create nested worktrees beneath it.
    if checkout.parent.name == ".worktrees" and checkout.parent.parent.name == "build":
        base_checkout = checkout.parent.parent.parent
        return {} if base_checkout == conventional_root else {repo: base_checkout}

    return {repo: checkout}


def _error_exit(args: argparse.Namespace, message: str, json_message: str | None = None) -> int:
    """Log *message*, emit the JSON error envelope under --json, and return 1.

    Args:
        args: Parsed argparse Namespace (for the ``--json`` gate).
        message: Human-readable error logged at ERROR level.
        json_message: Envelope message override (defaults to *message*) —
            preserves the legacy envelope strings exactly.

    Returns:
        The process exit code 1.

    """
    LOG.error("%s", message)
    if args.json:
        emit_json_status(1, message=json_message if json_message is not None else message)
    return 1


def _localize_cli_error(message: str | BaseException | None) -> str:
    """Translate one CLI error through its type, not through its wording."""
    if message is None:
        return ""
    if isinstance(message, UnsupportedAgentError):
        return text("Unsupported agent: %(agent)s", agent=message.agent)
    return text(str(message))


def _parse_stages(value: str) -> tuple[StageName, ...]:
    """Require an ordered, contiguous set of main queue stages."""
    names = tuple(part.strip() for part in value.split(","))
    try:
        stages = tuple(StageName(name) for name in names)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(text("Use current main queue stage names")) from exc
    if not stages or len(set(stages)) != len(stages):
        raise argparse.ArgumentTypeError(text("Stage names must be nonempty and unique"))
    if any(stage not in MAIN_STAGES for stage in stages):
        raise argparse.ArgumentTypeError(
            text("Learning and finished are implicit auxiliary stages")
        )
    indexes = [MAIN_STAGES.index(stage) for stage in stages]
    if indexes != list(range(indexes[0], indexes[-1] + 1)):
        raise argparse.ArgumentTypeError(text("Stage names must be contiguous and in queue order"))
    return stages


def build_parser(*, profile: str = "full") -> argparse.ArgumentParser:
    """Build the common parser with the selected command scope."""
    prog, stages = _PROFILES[profile]
    workers = 6 if profile == "full" else DEFAULT_WORKER_COUNT
    parser = build_automation_parser(
        prog=prog,
        description="Run the queue-owned automation pipeline.",
        max_workers_default=workers,
        max_workers_help=text(
            "Main worker capacity, 1-32 (default: %(workers)d).",
            workers=workers,
        ),
        add_github_throttle=True,
        add_gh_extra_path_root=True,
        dry_run_prefix="Preview queue work without agent calls, GitHub writes, or Git pushes.",
        agent_unified=True,
    )
    parser.allow_abbrev = False
    add_github_read_cache_args(parser)
    parser.set_defaults(profile=profile, stages=stages, force=False)
    parser.set_defaults(
        podman_machine=None,
        podman_machine_preflight_failed=False,
        podman_start_timeout=120,
        podman_health_timeout=60,
    )
    add_role_agent_args(parser)
    parser.add_argument(
        "--plan-review-panel",
        action="append",
        default=[],
        metavar=AGENT_SPEC_METAVAR,
        help=text(
            "Independent reviewer selection for the plan-review stage; repeat for more panel "
            "members. Overrides the plan-reviewer selection for the panel only."
        )
        + " "
        + AGENT_SPEC_HELP,
    )
    parser.add_argument(
        "--plan-review-aggregator",
        metavar=AGENT_SPEC_METAVAR,
        default=None,
        help=text(
            "Reviewer selection for the plan-review aggregate session. "
            "Defaults to the plan-reviewer selection."
        )
        + " "
        + AGENT_SPEC_HELP,
    )
    parser.add_argument(
        "--pr-review-panel",
        action="append",
        default=[],
        metavar=AGENT_SPEC_METAVAR,
        help=text(
            "Independent reviewer selection for the PR-review stage; repeat for more panel "
            "members. Overrides the implementation-reviewer selection for the panel only."
        )
        + " "
        + AGENT_SPEC_HELP,
    )
    parser.add_argument(
        "--pr-review-aggregator",
        metavar=AGENT_SPEC_METAVAR,
        default=None,
        help=text(
            "Reviewer selection for the PR-review aggregate session. "
            "Defaults to the implementation-reviewer selection."
        )
        + " "
        + AGENT_SPEC_HELP,
    )
    add_host_verification_pyxis_image_arg(parser)
    if profile == "full":
        parser.add_argument(
            "--stages",
            type=_parse_stages,
            help=text(
                "Comma-separated main stage names in queue order: %(stages)s",
                stages=",".join(MAIN_STAGES),
            ),
        )
        parser.add_argument(
            "--podman-machine",
            type=_parse_podman_machine_name,
            metavar="NAME",
            help=text(
                "Start and verify one AppleHV Podman machine in this host process before "
                "pipeline dispatch. The loop never stops, removes, or recreates the machine."
            ),
        )
        parser.add_argument(
            "--podman-start-timeout",
            type=_parse_positive_int,
            default=120,
            metavar="SECONDS",
            help=text("Maximum Podman machine start time (default: 120)."),
        )
        parser.add_argument(
            "--podman-health-timeout",
            type=_parse_positive_int,
            default=60,
            metavar="SECONDS",
            help=text("Maximum named-connection health-check time (default: 60)."),
        )
    if profile in {"full", "planning"}:
        parser.add_argument(
            "--force",
            action="store_true",
            help=text("Plan the selected issues again."),
        )
    parser.add_argument(
        "--update-plan",
        action="store_true",
        help=text(
            "Update each selected issue plan from current origin/main, then continue the queue."
        ),
    )
    parser.add_argument(
        "--artifact-backend",
        choices=("github-issue-comment", "filesystem", "github-discussion"),
        default="github-issue-comment",
        help=text(
            "Store plans and review findings in one selected backend (default: %(default)s)."
        ),
    )
    parser.add_argument(
        "--artifact-discussion-category",
        default="",
        metavar="NAME",
        help=text("GitHub Discussion category required by the github-discussion artifact backend."),
    )
    parser.add_argument(
        "--rebase",
        action="store_true",
        help=text("Rebase each selected worktree against origin/main, then continue the queue."),
    )
    parser.add_argument(
        "--reset-plan-review-session",
        action="store_true",
        help=text("Reset the reviewer conversation for explicit issues."),
    )
    parser.add_argument(
        "--issues",
        type=_parse_issue_list,
        default=None,
        help=text("Comma-separated issue numbers in one repository."),
    )
    parser.add_argument(
        "--prs",
        type=_parse_pr_list,
        default=None,
        help=text("Comma-separated PR numbers in one repository."),
    )
    parser.add_argument(
        "--watch-issues",
        nargs="?",
        const=300,
        default=None,
        type=int,
        metavar="SECONDS",
        help=text(
            "Keep a drained explicit --issues scope alive for at most SECONDS (default: 300) "
            "and re-read the repository's open issues on each idle poll. Requires --issues "
            "and cannot be combined with --prs. Accepted by every command; admitted issues "
            "enter only that command's configured stages."
        ),
    )
    parser.add_argument(
        "--repos",
        type=_parse_repo_list,
        default=None,
        help=text("Comma-separated repository names."),
    )
    parser.add_argument(
        "--org",
        nargs="?",
        const=_ORG_AUTODETECT,
        default=None,
        help=text(
            "Read repositories from this organization; omit NAME to detect the current owner."
        ),
    )
    parser.add_argument(
        "--projects-dir",
        type=str,
        default=None,
        help=text("Directory that contains repository checkouts."),
    )
    for name, default, help_text in (
        ("loops", 5 if profile == "full" else 1, "Repository discovery passes."),
        ("merge-attempts", 5, "Maximum merge attempts for one item."),
        ("parallel-repos", 1, "Concurrent repositories."),
        ("learning-workers", 1, "Independent host learning workers."),
        ("learning-queue-capacity", 1, "Maximum pending learning items."),
        ("review-iterations", None, "Override plan and PR review round budgets."),
        ("issue-limit", None, "Maximum eligible issues in the next stored issue wave."),
        ("poll-max-wait", 1200, "Maximum wait for a poll, in seconds."),
        ("rate-guard-threshold", 200, "Park jobs below this remaining GraphQL budget."),
        (
            "provider-max-concurrency",
            None,
            "Warn when the main work window exceeds this provider concurrency.",
        ),
    ):
        parser.add_argument(
            f"--{name}",
            type=_parse_positive_int,
            default=default,
            help=text(help_text),
        )
    for name, help_text in (
        ("no-advise", "Skip host advice before planning or implementation."),
        ("no-learn", "Do not create or execute learning intents."),
        ("nitpick", "Include nitpick findings in review."),
        (
            "run-pre-pr-tests",
            "Run the configurable pre-PR test gate for repositories without an automatic "
            "required-check profile; Hephaestus runs its required checks "
            "before initial PR creation.",
        ),
    ):
        parser.add_argument(f"--{name}", action="store_true", help=text(help_text))
    parser.add_argument(
        "--no-serialize-file-overlap",
        action="store_false",
        dest="serialize_file_overlap",
        default=True,
        help=text("Allow concurrent items whose planned files overlap."),
    )
    parser.add_argument(
        "--rate-guard",
        action="store_true",
        dest="rate_guard_enabled",
        default=True,
        help=text("Enable the GraphQL budget guard."),
    )
    parser.add_argument(
        "--no-rate-guard",
        action="store_false",
        dest="rate_guard_enabled",
        help=text("Disable the GraphQL budget guard."),
    )
    for name, default in (
        # None selects the provider-aware default in ``build_config``.
        ("planner", None),
        ("reviewer", AGENT_REVIEW_TIMEOUT),
        ("implementer", AGENT_IMPL_TIMEOUT),
        ("address-review", 7200),
        ("git-message", 1200),
        ("clone", 120),
        ("network", 120),
        ("git-lock", 7200),
        ("repository-lock-wait", 120),
        ("repository-contention", 600),
        ("gh", 120),
        ("metadata", 10),
        ("rebase", 2400),
        ("diff-collect", 60),
        ("pre-pr-test", None),
    ):
        parser.add_argument(
            f"--{name}-timeout", type=_parse_positive_int, default=default, metavar="SECONDS"
        )
    parser.add_argument(
        "--implementer-checkpoint-interval",
        type=_parse_non_negative_int,
        default=IMPLEMENTER_CHECKPOINT_INTERVAL_S,
        metavar="SECONDS",
        help=text(
            "Periodic implementer progress and lane checkpoint interval in seconds "
            "(default: 0, no periodic snapshots or events); dispatch and timeout "
            "checkpoints always apply."
        ),
    )
    parser.add_argument(
        "--phase-timeout",
        type=float,
        default=7800.0,
        help=text(
            "Timeout for each agent job in seconds; a nonpositive value disables this outer bound."
        ),
    )
    parser.add_argument(
        "--metrics-port",
        type=_parse_metrics_port,
        default=0,
        help=text("Local metrics and health port; 0 disables the listener."),
    )
    for name, default in (
        ("days", DEFAULT_EVENT_LOG_RETENTION_DAYS),
        ("count", DEFAULT_EVENT_LOG_RETENTION_COUNT),
    ):
        parser.add_argument(
            f"--event-log-retention-{name}",
            type=_parse_non_negative_int,
            default=default,
            help=text(
                "Inactive event-log retention %(name)s; 0 disables this limit.",
                name=name,
            ),
        )
    parser.add_argument(
        "--diagnostics-dir",
        type=_absolute_path,
        default=None,
        metavar="PATH",
        help=text(
            "Absolute node-local directory for event-log diagnostics, replacing the "
            "runtime-directory default. Unsupported on a shared filesystem; the run then "
            "takes no file lock. 0 or a relative path is rejected."
        ),
    )
    parser.add_argument(
        "--event-log-snapshot-interval-s",
        dest="snapshot_min_interval_s",
        type=_parse_positive_float,
        default=30.0,
        metavar="SECONDS",
        help=text("Minimum seconds between metrics-snapshot records; must be greater than zero."),
    )
    parser.add_argument(
        "--event-log-snapshot-idle-grace-s",
        dest="snapshot_idle_grace_s",
        type=_parse_non_negative_float,
        default=5.0,
        metavar="SECONDS",
        help=text("Seconds of idle time before metrics snapshots stop; 0 disables the idle gate."),
    )
    parser.add_argument(
        "--event-log-max-bytes",
        type=_parse_non_negative_int,
        default=DEFAULT_EVENT_LOG_ROTATE_BYTES,
        metavar="BYTES",
        help=text("Maximum active event-log size before rotation; 0 disables rotation."),
    )
    parser.add_argument(
        "--event-log-keep-rotated",
        type=_parse_non_negative_int,
        default=DEFAULT_EVENT_LOG_ROTATE_COUNT,
        metavar="COUNT",
        help=text("Rotated siblings to keep for the active event log; 0 keeps none."),
    )
    parser.add_argument(
        "--event-log-delete-on-exit",
        action="store_true",
        help=text(
            "Delete this run's event log and rotated siblings after a successful run; "
            "dry-run only reports the deletion."
        ),
    )
    parser.add_argument(
        "--plugin-skills-dir",
        type=Path,
        default=None,
        help=text("Obsolete compatibility option; review prompts use self-contained rubrics."),
    )
    parser.add_argument(
        "--evidence-receipt-dir",
        type=Path,
        default=None,
        help=text("Directory for private queue-job evidence receipts."),
    )
    return parser


def _validate_watch_issues(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject conflicting or out-of-range watch options."""
    if args.watch_issues is None:
        return
    if args.prs:
        parser.error(text("--watch-issues cannot be combined with --prs"))
    if not args.issues:
        parser.error(text("--watch-issues requires explicit --issues"))
    if args.watch_issues < 1:
        parser.error(text("--watch-issues must be at least 1 second"))


def parse_args(argv: list[str] | None = None, *, profile: str = "full") -> argparse.Namespace:
    """Parse one current command and reject conflicting issue scopes."""
    parser = build_parser(profile=profile)
    args = parser.parse_args(argv)
    for flag, dest in (
        ("agent", "agent"),
        ("planner", "planner"),
        ("plan-reviewer", "plan_reviewer"),
        ("implementer", "implementer"),
        ("implementation-reviewer", "implementation_reviewer"),
        ("merge-wait", "merge_wait"),
        ("drive-green", "drive_green"),
        ("plan-agent", "plan_agent"),
        ("impl-agent", "impl_agent"),
        ("cicd-agent", "cicd_agent"),
    ):
        try:
            setattr(args, f"{dest}_spec", parse_agent_spec(getattr(args, dest, None)))
        except ValueError as exc:
            parser.error(text("--%s: %s", flag, exc))
    if args.issue_limit is not None and (args.issues is not None or args.prs is not None):
        parser.error(text("--issue-limit cannot be combined with --issues or --prs"))
    if args.update_plan and not args.issues:
        parser.error(text("--update-plan requires explicit --issues"))
    if args.update_plan and StageName.PLANNING not in args.stages:
        parser.error(text("--update-plan requires the planning stage"))
    if args.rebase and not (args.issues or args.prs):
        parser.error(text("--rebase requires explicit --issues or --prs"))
    if args.rebase and StageName.IMPLEMENTATION not in args.stages:
        parser.error(text("--rebase requires the implementation stage"))
    if args.reset_plan_review_session and not args.issues:
        parser.error(text("--reset-plan-review-session requires explicit --issues"))
    _validate_watch_issues(parser, args)
    if (
        args.artifact_backend == "github-discussion"
        and not args.artifact_discussion_category.strip()
    ):
        parser.error(text("--artifact-discussion-category is required for GitHub Discussions"))
    return args


def _panel_active_stages(stages: set[StageName]) -> tuple[str, ...]:
    """Return the review stages selected by one command invocation."""
    return tuple(
        stage
        for stage, stage_name in (
            ("plan-review", StageName.PLAN_REVIEW),
            ("pr-review", StageName.PR_REVIEW),
        )
        if stage_name in stages
    )


def build_config(
    args: argparse.Namespace,
    org: str,
    repos: list[str],
    *,
    root_repos: list[str] | None = None,
    repo_source_factory: Callable[[Event], Iterator[str]] | None = None,
) -> PipelineConfig:
    """Build the queue configuration directly from current command options."""
    projects_dir = resolve_projects_dir(args.projects_dir, prefer_cwd_parent=True)
    stages = tuple(args.stages)
    scope = None if stages == MAIN_STAGES else PipelineScope(frozenset(stages))
    budgets = {"merge": args.merge_attempts}
    if args.review_iterations is not None:
        budgets.update(
            dict.fromkeys(
                ("plan_review_iter", "pr_review_iter", "pr_review_hard"), args.review_iterations
            )
        )
    common_fields = (
        "loops",
        "max_workers",
        "parallel_repos",
        "learning_workers",
        "learning_queue_capacity",
        "dry_run",
        "disable_pi_automation",
        "auth_status_timeout",
        "pi_isolation_adapter",
        "pi_dir",
        "codex_isolation_adapter",
        "codex_isolation_deployment_lock",
        "codex_isolation_deployment_lock_sha256",
        "gh_extra_path_root",
        "rate_guard_enabled",
        "rate_guard_threshold",
        "plugin_skills_dir",
        "planner_timeout",
        "reviewer_timeout",
        "implementer_timeout",
        "implementer_checkpoint_interval",
        "address_review_timeout",
        "git_message_timeout",
        "poll_max_wait",
        "clone_timeout",
        "network_timeout",
        "git_lock_timeout",
        "repository_lock_wait_timeout",
        "repository_contention_timeout",
        "gh_timeout",
        "metadata_timeout",
        "rebase_timeout",
        "diff_collect_timeout",
        "pre_pr_test_timeout",
        "no_advise",
        "nitpick",
        "run_pre_pr_tests",
        "serialize_file_overlap",
        "metrics_port",
        "snapshot_min_interval_s",
        "snapshot_idle_grace_s",
        "event_log_max_bytes",
        "event_log_keep_rotated",
        "event_log_delete_on_exit",
        "evidence_receipt_dir",
        "force",
        "rebase",
        "update_plan",
        "issue_limit",
        "host_verification_pyxis_quota_root",
        "podman_machine",
        "podman_machine_preflight_failed",
        "artifact_backend",
        "artifact_discussion_category",
        "provider_max_concurrency",
        "watch_issues",
    )
    options = {name: getattr(args, name) for name in common_fields}
    agent = args.agent_spec.agent or getattr(args, "agent", None) or "claude"

    def _pick(stage_dest: str, category_dest: str) -> AgentSpec:
        # Hierarchy: stage-specific -> loop-category -> global --agent.
        stage = cast(AgentSpec | None, getattr(args, f"{stage_dest}_spec", None))
        if stage is not None and not stage.is_unset:
            return stage
        category = cast(AgentSpec | None, getattr(args, f"{category_dest}_spec", None))
        if category is not None and not category.is_unset:
            return category
        return cast(AgentSpec, args.agent_spec)

    global_spec = cast(AgentSpec, args.agent_spec)
    specs: dict[str, AgentSpec] = {
        "planner_spec": _pick("planner", "plan_agent"),
        "plan_reviewer_spec": _pick("plan_reviewer", "plan_agent"),
        "implementer_spec": _pick("implementer", "impl_agent"),
        "implementation_reviewer_spec": _pick("implementation_reviewer", "impl_agent"),
        "merge_wait_spec": _pick("merge_wait", "cicd_agent"),
        "drive_green_spec": _pick("drive_green", "cicd_agent"),
    }
    if options["planner_timeout"] is None:
        # The flag was omitted. The stored budget follows the provider that
        # will run the PLANNING stage, but the budget is non-explicit:
        # stage_timeout resolves the provider default (OpenCode, fixed) or
        # the supplied adaptive ladder (every other provider) at use time.
        options["planner_timeout_explicit"] = False
        planner_provider = specs["planner_spec"].agent or agent
        options["planner_timeout"] = planner_timeout_for_provider(planner_provider)
    else:
        # An explicit --planner-timeout always wins; it never falls back.
        options["planner_timeout_explicit"] = True
    breaker_snapshots = None
    if args.metrics_port:
        from hephaestus.resilience import all_circuit_breaker_snapshots

        breaker_snapshots = all_circuit_breaker_snapshots
    review_panels = getattr(args, "review_panels", None)
    if review_panels is not None:
        plan_review_panel, pr_review_panel = review_panels
    else:
        # Direct callers skip the console runner's resolution pass, so build
        # panels from the scalar stage specs with the same scoped construction.
        # strict=False lets a derived unconfigured stage stay inert; stages with
        # explicit flags are strict inside build_panels, and inactive-stage
        # flags still raise.
        resolved_panels: dict[str, AgentSpec] = {}
        for slot, spec in (
            ("plan-reviewer", specs["plan_reviewer_spec"]),
            ("implementation-reviewer", specs["implementation_reviewer_spec"]),
        ):
            if spec is not None and not spec.is_unset:
                resolved_panels[slot] = spec
        review_panels = build_panels(
            args,
            resolved_panels,
            active_stages=_panel_active_stages(set(args.stages)),
            strict=False,
        )
        plan_review_panel, pr_review_panel = review_panels
    event_log_candidates = _pipeline_event_log_candidates(
        projects_dir,
        repos,
        has_repo_source=repo_source_factory is not None,
        diagnostics_dir=args.diagnostics_dir,
    )
    event_log_path = _select_pipeline_event_log_path(event_log_candidates)
    return PipelineConfig(
        org=org,
        repos=repos,
        plan_review_panel=plan_review_panel,
        pr_review_panel=pr_review_panel,
        repo_source_factory=repo_source_factory,
        package_version=get_version(),
        source_revision=_source_revision(),
        issues=list(dict.fromkeys(args.issues or [])),
        prs=list(dict.fromkeys(args.prs or [])),
        reset_plan_review_sessions=frozenset(args.issues)
        if args.reset_plan_review_session
        else frozenset(),
        agent=agent,
        global_spec=global_spec,
        planner_spec=specs["planner_spec"],
        plan_reviewer_spec=specs["plan_reviewer_spec"],
        implementer_spec=specs["implementer_spec"],
        implementation_reviewer_spec=specs["implementation_reviewer_spec"],
        merge_wait_spec=specs["merge_wait_spec"],
        drive_green_spec=specs["drive_green_spec"],
        phase_timeout_s=args.phase_timeout if args.phase_timeout > 0 else None,
        enable_learn=not args.no_learn,
        budget_overrides=budgets,
        circuit_breaker_snapshot_provider=breaker_snapshots,
        event_log_path=event_log_path,
        event_log_candidates=event_log_candidates,
        host_verification_pyxis_image=args.host_verification_pyxis_image
        or DEFAULT_HOST_VERIFICATION_PYXIS_IMAGE,
        projects_dir=projects_dir,
        repo_roots=_current_checkout_repo_roots(
            args, org, repos if root_repos is None else root_repos, projects_dir
        ),
        json_out=args.json,
        scope=scope,
        explicit_pr_review=args.profile == "review",
        **options,
    )


def _prepare_host_runtime(args: argparse.Namespace) -> int | None:
    """Check the selected host runtime before queue dispatch."""
    if args.podman_machine and not args.dry_run:
        try:
            prepare_podman_machine(
                args.podman_machine,
                start_timeout_s=args.podman_start_timeout,
                health_timeout_s=args.podman_health_timeout,
            )
        except PodmanMachineError as exc:
            LOG.warning(
                "Podman machine preflight failed. The queue will continue without the "
                "selected connection. The macOS implementation stage will use its native "
                "pre-PR check: %s",
                exc,
            )
            args.podman_machine = None
            args.podman_machine_preflight_failed = True
    selected = set(args.stages)
    if (
        not args.dry_run
        and sys.platform == "darwin"
        and selected.intersection({StageName.IMPLEMENTATION, StageName.MERGE_WAIT})
    ):
        from hephaestus.automation.runtime_diagnostics import require_virtual_environment

        try:
            require_virtual_environment(Path(sys.prefix))
        except RuntimeError as exc:
            message = str(exc)
            return _error_exit(args, _localize_cli_error(message), message)
    return None


def _warn_provider_concurrency(
    config: PipelineConfig,
    global_spec: AgentSpec,
    resolved_slots: dict[str, AgentSpec],
) -> None:
    """Warn once when the main work window exceeds the optional provider bound."""
    provider_cap = config.provider_max_concurrency
    work_window = max(1, config.parallel_repos * config.max_workers)
    if provider_cap is not None and work_window > provider_cap:
        providers = sorted(
            {spec.agent or global_spec.agent or config.agent for spec in resolved_slots.values()}
        )
        LOG.warning(
            "Provider concurrency warning: C=%d exceeds N=%d for active providers %s. "
            "Lower --max-workers or --parallel-repos.",
            work_window,
            provider_cap,
            ",".join(providers),
        )


def _run(args: argparse.Namespace, *, profile: str) -> int:
    """Run one queue command after argument parsing."""
    configure_github_throttle_from_args(args)
    configure_github_read_cache_from_args(args)
    _setup_logging(args.verbose, args.log_format, quiet=args.quiet, log_file=args.log_file)
    from hephaestus.automation.runtime_diagnostics import runtime_identity

    identity = runtime_identity()
    LOG.info("Runtime identity: %s", identity, extra={"runtime_identity": identity})
    preflight_exit = _prepare_host_runtime(args)
    if preflight_exit is not None:
        return preflight_exit
    selected = set(args.stages)
    active_slots = tuple(
        dict.fromkeys(
            slot
            for stage, stage_slots in _STAGE_SLOTS.items()
            if stage in selected
            for slot in stage_slots
        )
    )
    active_stages = _panel_active_stages(selected)
    try:
        global_spec, resolved_slots = resolve_role_agents(
            args, active_slots, resolver=resolve_agent
        )
        args.agent_spec = global_spec
        args.agent = global_spec.agent
        panels = build_panels(
            args,
            resolved_slots,
            active_stages=active_stages,
            resolver=resolve_agent,
        )
    except ValueError as exc:
        build_parser(profile=profile).error(_localize_cli_error(exc))
    args.review_panels = panels
    for slot, spec in resolved_slots.items():
        setattr(args, f"{slot.replace('-', '_')}_spec", spec)
    org, repos, error = _resolve_org_and_repos(args)
    if error:
        return _error_exit(args, _localize_cli_error(error), error)
    streaming = args.org is not None and not args.repos and not (args.issues or args.prs)
    root_repos = repos
    if streaming:
        cwd_org, cwd_repo = _detect_cwd_repo(metadata_timeout=args.metadata_timeout)
        if cwd_org and cwd_repo and cwd_org.casefold() == org.casefold():
            root_repos = [cwd_repo]
    config = build_config(
        args,
        org,
        repos,
        root_repos=root_repos,
        repo_source_factory=(
            lambda shutdown: _iter_gh_repos(
                org, network_timeout=args.network_timeout, shutdown=shutdown
            )
        )
        if streaming
        else None,
    )
    if not repos and not streaming:
        return _error_exit(
            args,
            text("Repo list is empty; nothing to do."),
            "empty repo list",
        )
    _warn_provider_concurrency(config, global_spec, resolved_slots)
    if not args.dry_run and repos:
        _preflight_token_scopes(org, repos[0], timeout=args.gh_timeout)
    LOG.info("Queue stages: %s", ",".join(args.stages))
    from hephaestus.automation.pipeline.coordinator import run_pipeline
    from hephaestus.utils.terminal import install_sigtstp_only

    install_sigtstp_only()
    try:
        with event_log_lifecycle(
            config.event_log_path,
            retention_days=args.event_log_retention_days,
            retention_count=args.event_log_retention_count,
            dry_run=args.dry_run,
            rotate_bytes=config.event_log_max_bytes,
            rotate_count=config.event_log_keep_rotated,
            candidates=config.event_log_candidates,
        ) as event_log_handle:
            runtime_config = replace(
                config,
                event_log_path=(event_log_handle.path if event_log_handle is not None else None),
                event_log_handle=event_log_handle,
            )
            exit_code = run_pipeline(runtime_config)
            if exit_code == 0 and config.event_log_delete_on_exit and event_log_handle is not None:
                delete_run_event_log_files(event_log_handle, dry_run=config.dry_run)
            return exit_code
    except KeyboardInterrupt:
        if args.json:
            emit_json_status(130, message="interrupted")
        return 130


def main(argv: list[str] | None = None, *, profile: str = "full") -> int:
    """Admit the selected roles and run the queue with one configuration."""
    args = parse_args(argv, profile=profile)
    try:
        return _run(args, profile=profile)
    except (_PipelineCliError, PromptCatalogPreflightError) as exc:
        if not args.json:
            raise
        return _error_exit(args, str(exc), exc.json_message)
