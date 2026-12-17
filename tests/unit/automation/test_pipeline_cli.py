"""Test the shared command boundary for queue execution."""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import logging
import tomllib
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType

import pytest

from hephaestus.agents.catalog import UnsupportedAgentError
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.pipeline.routing import StageName
from hephaestus.cli.localization import using_localizer


def _cli() -> ModuleType:
    """Load the current queue command module."""
    return importlib.import_module("hephaestus.automation.pipeline_cli")


def test_current_pipeline_help_uses_active_catalog_without_syntax_changes() -> None:
    """Translate authored help and keep parser tokens unchanged."""
    cli = _cli()
    catalog = {
        "Run the queue-owned automation pipeline.": "Exécuter la file automatisée.",
        "Comma-separated repository names.": "Noms de dépôts séparés par des virgules.",
    }

    with using_localizer(catalog):
        parser = cli.build_parser()

    help_text = parser.format_help()
    assert "Exécuter la file automatisée." in help_text
    assert "Noms de dépôts séparés par des virgules." in help_text
    assert "--repos REPOS" in help_text


def test_pipeline_scope_error_uses_stable_human_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Translate a static scope error without changing its stored English form."""
    cli = _cli()
    args = cli.parse_args(["--repos", "one,two", "--issues", "1", "--dry-run"])
    source = "--issues/--prs require exactly one repository via --repos REPO."
    monkeypatch.setattr(cli, "_detect_cwd_repo", lambda **_kwargs: ("acme", "widget"))

    with using_localizer({source: "--issues/--prs exige un seul dépôt via --repos REPO."}):
        _org, _repos, error = cli._resolve_org_and_repos(args)
        rendered = cli._localize_cli_error(error)

    assert error == source
    assert rendered == "--issues/--prs exige un seul dépôt via --repos REPO."


def test_podman_name_error_uses_stable_human_template() -> None:
    """Translate the authored Podman-name error at the parser boundary."""
    cli = _cli()
    source = "Invalid Podman machine name."

    with using_localizer({source: "Nom de machine Podman non valide."}):
        with pytest.raises(argparse.ArgumentTypeError, match="Nom de machine"):
            cli._parse_podman_machine_name("bad name")


def test_unsupported_agent_error_is_localized() -> None:
    """Localize by error type instead of by matching human wording."""
    cli = _cli()
    error = UnsupportedAgentError("ghost")
    template = "Unsupported agent: %(agent)s"

    with using_localizer({template: "Agent non pris en charge : %(agent)s"}):
        rendered = cli._localize_cli_error(error)

    assert rendered == "Agent non pris en charge : ghost"
    assert cli._localize_cli_error("Unsupported agent: ghost") == "Unsupported agent: ghost"


def test_unsupported_agent_localization_ignores_changed_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change to the human text cannot break the localized message."""
    cli = _cli()
    error = UnsupportedAgentError("ghost")
    monkeypatch.setattr(UnsupportedAgentError, "__str__", lambda _self: "PROSE CHANGED")

    with using_localizer({"Unsupported agent: %(agent)s": "Agente desconocido: %(agent)s"}):
        rendered = cli._localize_cli_error(error)

    assert rendered == "Agente desconocido: ghost"


@pytest.mark.parametrize(
    ("profile", "stages"),
    [
        ("full", None),
        ("planning", {StageName.PLANNING, StageName.PLAN_REVIEW}),
        (
            "implementation",
            {StageName.IMPLEMENTATION, StageName.PR_REVIEW, StageName.MERGE_WAIT},
        ),
        ("review", {StageName.PR_REVIEW}),
    ],
)
def test_command_profiles_use_one_queue_builder(
    tmp_path: Path, profile: str, stages: set[StageName] | None
) -> None:
    """Each command keeps its declared queue scope and merge budget."""
    cli = _cli()
    args = cli.parse_args(
        ["--agent", "claude", "--issues", "7,8", "--projects-dir", str(tmp_path)],
        profile=profile,
    )

    config = cli.build_config(args, "acme", ["widget"])

    assert config.issues == [7, 8]
    assert config.budget_overrides["merge"] == 5
    assert (config.scope.stages if config.scope is not None else None) == stages
    assert config.explicit_pr_review is (profile == "review")


def test_actual_stage_names_set_a_contiguous_scope(tmp_path: Path) -> None:
    """A current stage selection reaches the existing route table."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "claude",
            "--stages",
            "plan_review,implementation,pr_review",
            "--merge-attempts",
            "9",
            "--max-workers",
            "4",
            "--projects-dir",
            str(tmp_path),
        ]
    )

    config = cli.build_config(args, "acme", ["widget"])

    assert config.scope is not None
    assert config.scope.stages == {
        StageName.PLAN_REVIEW,
        StageName.IMPLEMENTATION,
        StageName.PR_REVIEW,
    }
    assert config.budget_overrides["merge"] == 9
    assert config.max_workers == 4


@pytest.mark.parametrize(
    "selection",
    ["", "plan", "planning,pr_review", "pr_review,planning", "planning,planning", "learning"],
)
def test_invalid_stage_scope_is_rejected(selection: str) -> None:
    """Reject empty, retired, duplicate, reversed, and discontinuous stage lists."""
    with pytest.raises(SystemExit) as error:
        _cli().parse_args(["--stages", selection])
    assert error.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["--phases", "plan"],
        ["--drive-green-loops", "3"],
        ["--drive-green-all"],
        ["--parallel", "3"],
        ["--epic", "7"],
        ["--analyze"],
        ["--resume"],
        ["--no-auto-merge"],
        ["--no-skip-closed"],
        ["--no-follow-up"],
        ["--no-ui"],
        ["--system-prompt", "old.md"],
        ["--health-check"],
    ],
)
def test_retired_flags_have_no_alias(argv: list[str]) -> None:
    """Removed flags cannot select an old execution path."""
    with pytest.raises(SystemExit) as error:
        _cli().parse_args(argv)
    assert error.value.code == 2


def test_role_and_host_controls_reach_the_queue(tmp_path: Path) -> None:
    """Current role, isolation, learning, and timeout controls remain available."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "codex",
            "--planner",
            "codex:sol:high",
            "--implementation-reviewer",
            "codex:terra:xhigh",
            "--implementer",
            "codex:luna:medium",
            "--planner-timeout",
            "11",
            "--reviewer-timeout",
            "12",
            "--implementer-timeout",
            "13",
            "--learning-workers",
            "2",
            "--learning-queue-capacity",
            "3",
            "--codex-isolation-adapter",
            "adapter",
            "--evidence-receipt-dir",
            str(tmp_path / "receipts"),
            "--projects-dir",
            str(tmp_path),
        ],
        profile="implementation",
    )

    config = cli.build_config(args, "acme", ["widget"])

    assert (
        config.planner_spec.model_reference(),
        config.implementation_reviewer_spec.model_reference(),
        config.implementer_spec.model_reference(),
    ) == ("sol:high", "terra:xhigh", "luna:medium")
    assert (config.planner_timeout, config.reviewer_timeout, config.implementer_timeout) == (
        11,
        12,
        13,
    )
    assert (config.learning_workers, config.learning_queue_capacity) == (2, 3)
    assert config.codex_isolation_adapter == "adapter"
    assert config.evidence_receipt_dir == tmp_path / "receipts"


@pytest.mark.parametrize(
    ("module", "profile"),
    [
        ("loop_runner", "full"),
        ("planner", "planning"),
        ("implementer", "implementation"),
        ("pr_reviewer", "review"),
    ],
)
def test_retained_commands_delegate_without_another_config(
    monkeypatch: pytest.MonkeyPatch, module: str, profile: str
) -> None:
    """Each retained entry point delegates once and preserves the exit code."""
    calls: list[tuple[list[str] | None, str]] = []

    def run(argv: list[str] | None = None, *, profile: str = "full") -> int:
        calls.append((argv, profile))
        return 75

    monkeypatch.setattr(_cli(), "main", run)
    entrypoint = importlib.import_module(f"hephaestus.automation.{module}")

    assert entrypoint.main(["--dry-run"]) == 75
    assert calls == [(["--dry-run"], profile)]


@pytest.mark.parametrize(
    "module",
    [
        "plan_reviewer",
        "audit_reviewer",
        "ci_driver",
        "agent_stage",
        "_implement_phase",
        "_plan_phase",
        "_pr_create_phase",
        "_stage_context",
        "_interfaces",
        "pr_manager",
        "pr_discovery",
        "ci_check_inspector",
        "post_merge_processor",
        "advise_runner",
        "follow_up",
        "issue_dedup",
        "comment_difficulty",
        "pr_review_core",
        "curses_ui",
        "status_tracker",
        "state",
        "planner_state",
        "implementer_state",
        "review_state",
    ],
)
def test_retired_automation_modules_are_absent(module: str) -> None:
    """A retired module cannot expose another execution owner."""
    assert importlib.util.find_spec(f"hephaestus.automation.{module}") is None


def test_retired_console_commands_are_absent() -> None:
    """Only retained commands remain in the installed console surface."""
    root = Path(__file__).resolve().parents[3]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert {
        "hephaestus-audit-prs",
        "hephaestus-drive-prs-green",
        "hephaestus-agent-stage",
        "hephaestus-merge-prs",
    }.isdisjoint(project["project"]["scripts"])


@pytest.mark.parametrize("profile", ["full", "planning", "implementation", "review"])
@pytest.mark.parametrize("provider", ["claude", "codex", "opencode"])
def test_provider_owned_model_defaults_stay_empty(
    tmp_path: Path, profile: str, provider: str
) -> None:
    """The queue passes empty model choices to the selected provider."""
    cli = _cli()
    args = cli.parse_args(["--agent", provider, "--projects-dir", str(tmp_path)], profile=profile)
    config = cli.build_config(args, "acme", ["widget"])
    assert all(
        not (slot.model or slot.thinking)
        for slot in (
            config.global_spec,
            config.planner_spec,
            config.plan_reviewer_spec,
            config.implementer_spec,
            config.implementation_reviewer_spec,
            config.merge_wait_spec,
            config.drive_green_spec,
        )
    )


@pytest.mark.parametrize("profile", ["full", "planning", "implementation", "review"])
def test_command_dispatch_preserves_terminal_json(
    profile: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The coordinator emits the only terminal JSON record."""
    from hephaestus.automation.pipeline import coordinator
    from hephaestus.cli.utils import emit_json_status

    cli = _cli()

    def run(config: PipelineConfig) -> int:
        assert config.json_out is True
        emit_json_status(0, review_run_reasons={"explicit-review": 1})
        return 0

    monkeypatch.setattr(cli, "_resolve_org_and_repos", lambda args: ("acme", ["widget"], None))
    monkeypatch.setattr(cli, "_current_checkout_repo_roots", lambda *args: {})
    monkeypatch.setattr(cli, "resolve_agent", lambda agent, **kwargs: agent or "claude")
    monkeypatch.setattr(cli, "event_log_lifecycle", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(coordinator, "run_pipeline", run)

    assert cli.main(["--agent", "claude", "--dry-run", "--json"], profile=profile) == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"status": "ok", "exit_code": 0, "review_run_reasons": {"explicit-review": 1}}
    ]


@pytest.mark.parametrize("profile", ["full", "planning", "implementation", "review"])
def test_command_dispatch_reports_interrupt(
    profile: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An interrupted queue exits with one JSON error record."""
    from hephaestus.automation.pipeline import coordinator

    cli = _cli()

    def run(config: PipelineConfig) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_resolve_org_and_repos", lambda args: ("acme", ["widget"], None))
    monkeypatch.setattr(cli, "_current_checkout_repo_roots", lambda *args: {})
    monkeypatch.setattr(cli, "resolve_agent", lambda agent, **kwargs: agent or "claude")
    monkeypatch.setattr(cli, "event_log_lifecycle", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(coordinator, "run_pipeline", run)

    assert cli.main(["--agent", "claude", "--dry-run", "--json"], profile=profile) == 130
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(records) == 1
    assert records[0]["exit_code"] == 130
    assert records[0]["message"] == "interrupted"


def _patch_pipeline_main_prerequisites(cli: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate queue command startup from repository and agent discovery."""
    monkeypatch.setattr(cli, "_resolve_org_and_repos", lambda args: ("acme", ["widget"], None))
    monkeypatch.setattr(cli, "_current_checkout_repo_roots", lambda *args: {})
    monkeypatch.setattr(cli, "resolve_agent", lambda agent, **kwargs: agent or "claude")
    monkeypatch.setattr(cli, "event_log_lifecycle", lambda *args, **kwargs: nullcontext())


def test_json_reports_logging_setup_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emit one JSON error when command logging cannot start."""
    cli = _cli()
    monkeypatch.setattr(
        cli,
        "configure_cli_logging",
        lambda **kwargs: (_ for _ in ()).throw(OSError("read-only directory")),
    )

    source = "Cannot open log file %(path)r: %(error)s. Check the parent directory and permissions."
    with using_localizer({source: "Impossible d'ouvrir %(path)r : %(error)s."}):
        assert cli.main(["--json", "--dry-run"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 1
    assert payload["message"].startswith("Cannot open log file")


def test_json_reports_token_preflight_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emit one JSON error when the GitHub token preflight fails."""
    cli = _cli()
    _patch_pipeline_main_prerequisites(cli, monkeypatch)
    monkeypatch.setattr(
        cli,
        "gh_call",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            cli.subprocess.CalledProcessError(1, ["gh"], stderr="denied")
        ),
    )

    source = (
        "ERROR: `gh` cannot read %(org)s/%(repo)s with the current token.\n"
        "  %(detail)s\n"
        "  Required scopes: repo (classic) OR Issues+PRs+Contents Read & Write "
        "(fine-grained).\n"
        "  Check with: gh auth status"
    )
    with using_localizer({source: "Échec GitHub pour %(org)s/%(repo)s : %(detail)s"}):
        assert cli.main(["--json", "--agent", "claude"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 1
    assert "current token" in payload["message"]


def test_json_reports_prompt_catalog_preflight_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emit one JSON error when the packaged prompt catalog is unavailable."""
    from hephaestus.automation.pipeline import coordinator_types

    cli = _cli()
    _patch_pipeline_main_prerequisites(cli, monkeypatch)
    monkeypatch.setattr(
        coordinator_types.PromptCatalog,
        "current",
        lambda: (_ for _ in ()).throw(OSError("catalog unavailable")),
    )

    source = "ERROR: Prompt templates missing or unreadable — reinstall: `uv sync`."
    with using_localizer({source: "Modèles indisponibles."}):
        assert cli.main(["--json", "--agent", "claude", "--dry-run"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 1
    assert payload["message"].startswith("ERROR: Prompt templates missing or unreadable")


def test_bounded_int_accepts_minimum_and_rejects_below_minimum() -> None:
    """Each bounded setting keeps its own inclusive lower bound."""
    cli = _cli()
    assert cli._parse_positive_int("1") == 1
    assert cli._parse_non_negative_int("0") == 0

    with pytest.raises(argparse.ArgumentTypeError, match="expected a positive integer, got 0"):
        cli._parse_positive_int("0")
    with pytest.raises(argparse.ArgumentTypeError, match="expected a non-negative integer, got -1"):
        cli._parse_non_negative_int("-1")


def test_bounded_int_error_messages_are_unchanged() -> None:
    """The shared factory renders the exact prior messages for both settings."""
    cli = _cli()
    cases = (
        (cli._parse_positive_int, "abc", "expected a positive integer, got 'abc'"),
        (cli._parse_positive_int, "0", "expected a positive integer, got 0"),
        (
            cli._parse_non_negative_int,
            "abc",
            "expected a non-negative integer, got 'abc'",
        ),
        (cli._parse_non_negative_int, "-2", "expected a non-negative integer, got -2"),
    )
    for parser, value, message in cases:
        with pytest.raises(argparse.ArgumentTypeError) as exc_info:
            parser(value)
        assert str(exc_info.value) == message


def test_artifact_backend_defaults_to_issue_comments() -> None:
    """Verify that issue comments remain the default artifact backend."""
    cli = _cli()
    args = cli.parse_args([])
    config = cli.build_config(args, "acme", ["widget"])
    assert config.artifact_backend == "github-issue-comment"
    assert config.artifact_discussion_category == ""


def test_discussion_artifact_backend_requires_and_retains_category(tmp_path: Path) -> None:
    """Verify Discussion configuration requires and retains its category."""
    cli = _cli()
    with pytest.raises(SystemExit):
        cli.parse_args(["--artifact-backend", "github-discussion"])
    args = cli.parse_args(
        [
            "--artifact-backend",
            "github-discussion",
            "--artifact-discussion-category",
            "Automation",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    config = cli.build_config(args, "acme", ["widget"])
    assert config.artifact_backend == "github-discussion"
    assert config.artifact_discussion_category == "Automation"


def test_parser_accepts_the_panel_flags(tmp_path: Path) -> None:
    """The panel flags are accepted by the queue parser."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "claude",
            "--plan-review-panel",
            "claude:sol",
            "--plan-review-panel",
            "codex:grok:low",
            "--plan-review-aggregator",
            "opencode:mimo",
            "--pr-review-aggregator",
            "claude",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    assert args.plan_review_panel == ["claude:sol", "codex:grok:low"]
    assert args.plan_review_aggregator == "opencode:mimo"
    assert args.pr_review_aggregator == "claude"
    assert args.pr_review_panel == []


def test_build_config_derives_two_slot_panels_from_the_resolved_selections(tmp_path: Path) -> None:
    """A direct caller with resolved selections gets default two-slot panels."""
    from hephaestus.automation.review_contracts import ReviewPanelPolicy

    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "codex",
            "--issues",
            "7",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    config = cli.build_config(args, "acme", ["widget"])
    assert isinstance(config.plan_review_panel, ReviewPanelPolicy)
    assert isinstance(config.pr_review_panel, ReviewPanelPolicy)
    assert len(config.plan_review_panel.reviewers) == 2
    assert len(config.pr_review_panel.reviewers) == 2
    assert config.plan_review_panel.aggregator.agent == "codex"
    assert config.pr_review_panel.aggregator.agent == "codex"


def test_build_config_leaves_panels_none_when_the_stage_is_unset(tmp_path: Path) -> None:
    """An unset stage selection leaves panels unset rather than inventing a default."""
    cli = _cli()
    args = cli.parse_args(["--projects-dir", str(tmp_path)])
    config = cli.build_config(args, "acme", ["widget"])
    assert config.plan_review_panel is None
    assert config.pr_review_panel is None


def test_malformed_panel_flag_exits_through_the_parser_error_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed panel flag exits through the queue error path, not a traceback."""
    from hephaestus.agents.selection import AgentSpec

    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "claude",
            "--plan-review-panel",
            "ghost",
            "--issues",
            "7",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    monkeypatch.setattr(
        cli,
        "resolve_role_agents",
        lambda *a, **k: (AgentSpec("claude"), {"plan-reviewer": AgentSpec("claude")}),
    )

    with pytest.raises(SystemExit) as exit_error:
        cli._run(args, profile="full")

    assert exit_error.value.code == 2


def test_provider_max_concurrency_propagates_to_pipeline_config(tmp_path: Path) -> None:
    """The optional provider cap reaches the queue configuration."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--provider-max-concurrency",
            "3",
            "--projects-dir",
            str(tmp_path),
        ]
    )

    config = cli.build_config(args, "acme", ["widget"])

    assert config.provider_max_concurrency == 3


def test_provider_max_concurrency_defaults_to_none(tmp_path: Path) -> None:
    """Omitting the option preserves the unbounded provider configuration."""
    cli = _cli()
    args = cli.parse_args(["--projects-dir", str(tmp_path)])

    config = cli.build_config(args, "acme", ["widget"])

    assert config.provider_max_concurrency is None


def test_provider_max_concurrency_rejects_zero() -> None:
    """The provider cap has the same positive-integer boundary as other caps."""
    with pytest.raises(SystemExit) as error:
        _cli().parse_args(["--provider-max-concurrency", "0"])

    assert error.value.code == 2


@pytest.mark.parametrize(
    ("provider_cap", "warning_expected"),
    [(1, True), (2, False), (3, False)],
    ids=["N-1", "N", "N+1"],
)
def test_provider_max_concurrency_warns_only_above_the_cap(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    provider_cap: int,
    warning_expected: bool,
) -> None:
    """C=N+1 warns once; C=N and C=N-1 do not warn."""
    from hephaestus.automation.pipeline import coordinator

    cli = _cli()
    _patch_pipeline_main_prerequisites(cli, monkeypatch)
    monkeypatch.setattr(cli, "_setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(coordinator, "run_pipeline", lambda config: 0)
    caplog.set_level(logging.WARNING)

    assert (
        cli.main(
            [
                "--agent",
                "claude",
                "--dry-run",
                "--max-workers",
                "2",
                "--provider-max-concurrency",
                str(provider_cap),
            ]
        )
        == 0
    )

    warnings = [record for record in caplog.records if "provider" in record.getMessage().lower()]
    assert len(warnings) == int(warning_expected)
    if warning_expected:
        message = warnings[0].getMessage()
        assert "C=2" in message
        assert "N=1" in message
        assert "claude" in message
        assert "--max-workers" in message
        assert "--parallel-repos" in message


def test_provider_max_concurrency_omitted_does_not_warn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No provider cap means no provider-concurrency warning."""
    from hephaestus.automation.pipeline import coordinator

    cli = _cli()
    _patch_pipeline_main_prerequisites(cli, monkeypatch)
    monkeypatch.setattr(cli, "_setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(coordinator, "run_pipeline", lambda config: 0)
    caplog.set_level(logging.WARNING)

    assert cli.main(["--agent", "claude", "--dry-run", "--max-workers", "2"]) == 0

    assert not [record for record in caplog.records if "provider" in record.getMessage().lower()]


def test_provider_max_concurrency_warning_lists_sorted_active_providers_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Mixed resolved roles produce one conservative warning with unique names."""
    from hephaestus.automation.pipeline import coordinator

    cli = _cli()
    _patch_pipeline_main_prerequisites(cli, monkeypatch)
    monkeypatch.setattr(cli, "_setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(coordinator, "run_pipeline", lambda config: 0)
    caplog.set_level(logging.WARNING)

    assert (
        cli.main(
            [
                "--agent",
                "claude",
                "--plan-agent",
                "opencode",
                "--impl-agent",
                "codex",
                "--cicd-agent",
                "opencode",
                "--dry-run",
                "--max-workers",
                "2",
                "--parallel-repos",
                "2",
                "--provider-max-concurrency",
                "3",
            ]
        )
        == 0
    )

    warnings = [record for record in caplog.records if "provider" in record.getMessage().lower()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "C=4" in message
    assert "N=3" in message
    providers = message.split("active providers ", 1)[1].split(".", 1)[0]
    assert providers == "codex,opencode"


def test_planning_scope_with_every_active_role_explicit_and_no_global_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planning invocation builds only the plan-review panel."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.review_contracts import ReviewPanelPolicy

    cli = _cli()
    args = cli.parse_args(
        [
            "--planner",
            "codex",
            "--plan-reviewer",
            "codex",
            "--repos",
            "widget",
            "--org",
            "acme",
            "--issues",
            "7",
            "--dry-run",
            "--projects-dir",
            str(tmp_path),
        ],
        profile="planning",
    )
    monkeypatch.setattr(
        cli,
        "resolve_role_agents",
        lambda *a, **k: (
            AgentSpec(),
            {"planner": AgentSpec(agent="codex"), "plan-reviewer": AgentSpec(agent="codex")},
        ),
    )
    monkeypatch.setattr("hephaestus.automation.pipeline.coordinator.run_pipeline", lambda config: 0)

    assert cli._run(args, profile="planning") == 0
    plan_panel, pr_panel = args.review_panels
    assert isinstance(plan_panel, ReviewPanelPolicy)
    assert len(plan_panel.reviewers) == 2
    assert plan_panel.aggregator.agent == "codex"
    assert pr_panel is None


def test_review_scope_with_every_active_role_explicit_and_no_global_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review invocation builds only the pr-review panel."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.review_contracts import ReviewPanelPolicy

    cli = _cli()
    args = cli.parse_args(
        [
            "--implementation-reviewer",
            "claude",
            "--repos",
            "widget",
            "--org",
            "acme",
            "--issues",
            "7",
            "--dry-run",
            "--projects-dir",
            str(tmp_path),
        ],
        profile="review",
    )
    monkeypatch.setattr(
        cli,
        "resolve_role_agents",
        lambda *a, **k: (AgentSpec(), {"implementation-reviewer": AgentSpec(agent="claude")}),
    )
    monkeypatch.setattr("hephaestus.automation.pipeline.coordinator.run_pipeline", lambda config: 0)

    assert cli._run(args, profile="review") == 0
    plan_panel, pr_panel = args.review_panels
    assert pr_panel is not None
    assert isinstance(pr_panel, ReviewPanelPolicy)
    assert pr_panel.aggregator.agent == "claude"
    assert plan_panel is None


def test_direct_build_config_applies_heterogeneous_explicit_panels(tmp_path: Path) -> None:
    """Direct builder applies explicit reviewers/aggregators/model/effort."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.review_contracts import ReviewPanelPolicy

    cli = _cli()
    args = cli.parse_args(
        [
            "--plan-review-panel",
            "codex:grok:low",
            "--plan-review-panel",
            "claude::high",
            "--plan-review-aggregator",
            "opencode:mimo",
            "--pr-review-panel",
            "codex:grok:low",
            "--pr-review-panel",
            "claude::high",
            "--pr-review-aggregator",
            "codex",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    config = cli.build_config(args, "acme", ["widget"])

    plan = config.plan_review_panel
    pr = config.pr_review_panel
    assert isinstance(plan, ReviewPanelPolicy)
    assert isinstance(pr, ReviewPanelPolicy)
    assert len(plan.reviewers) == 2
    assert plan.reviewers[0].selection == AgentSpec(agent="codex", model="grok", thinking="low")
    assert plan.reviewers[1].selection == AgentSpec(agent="claude", thinking="high")
    assert plan.aggregator == AgentSpec(agent="opencode", model="mimo")
    assert pr.reviewers[0].selection == AgentSpec(agent="codex", model="grok", thinking="low")
    assert pr.reviewers[1].selection == AgentSpec(agent="claude", thinking="high")
    assert pr.aggregator == AgentSpec(agent="codex")


@pytest.mark.parametrize(
    ("profile", "expected_active", "expected_inactive"),
    [
        ("planning", "plan_review_panel", "pr_review_panel"),
        ("review", "pr_review_panel", "plan_review_panel"),
    ],
)
def test_direct_build_config_scopes_panels_to_the_active_stages(
    profile: str,
    expected_active: str,
    expected_inactive: str,
    tmp_path: Path,
) -> None:
    """Direct builder leaves inactive stages unset for scoped profiles."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "claude",
            "--projects-dir",
            str(tmp_path),
        ],
        profile=profile,
    )
    config = cli.build_config(args, "acme", ["widget"])

    assert getattr(config, expected_active) is not None
    assert getattr(config, expected_inactive) is None


def test_direct_build_config_rejects_explicit_flags_for_an_inactive_stage(tmp_path: Path) -> None:
    """Direct builder rejects panel flags for an out-of-scope stage."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "claude",
            "--plan-review-panel",
            "codex",
            "--projects-dir",
            str(tmp_path),
        ],
        profile="review",
    )

    with pytest.raises(ValueError, match="inactive stage"):
        cli.build_config(args, "acme", ["widget"])


def test_direct_build_config_rejects_a_one_reviewer_explicit_panel(tmp_path: Path) -> None:
    """Direct builder does not silently substitute an invalid one-reviewer panel."""
    cli = _cli()
    args = cli.parse_args(
        [
            "--agent",
            "claude",
            "--plan-review-panel",
            "claude",
            "--projects-dir",
            str(tmp_path),
        ]
    )

    with pytest.raises(ValueError, match="between 2 and 4 reviewers"):
        cli.build_config(args, "acme", ["widget"])


def test_direct_build_config_mixed_plan_panel_and_unset_pr_panel(tmp_path: Path) -> None:
    """A fully specified plan panel leaves the unconfigured PR panel inert."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.review_contracts import ReviewPanelPolicy

    cli = _cli()
    args = cli.parse_args(
        [
            "--plan-review-panel",
            "codex::high",
            "--plan-review-panel",
            "claude",
            "--plan-review-aggregator",
            "opencode:mimo",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    config = cli.build_config(args, "acme", ["widget"])

    plan = config.plan_review_panel
    assert isinstance(plan, ReviewPanelPolicy)
    assert plan.reviewers[0].selection == AgentSpec(agent="codex", thinking="high")
    assert plan.reviewers[1].selection == AgentSpec(agent="claude")
    assert plan.aggregator == AgentSpec(agent="opencode", model="mimo")
    assert config.pr_review_panel is None


def test_direct_build_config_mixed_pr_panel_and_unset_plan_panel(tmp_path: Path) -> None:
    """A fully specified PR panel leaves the unconfigured plan panel inert."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.review_contracts import ReviewPanelPolicy

    cli = _cli()
    args = cli.parse_args(
        [
            "--pr-review-panel",
            "codex",
            "--pr-review-panel",
            "claude",
            "--pr-review-aggregator",
            "opencode:mimo",
            "--projects-dir",
            str(tmp_path),
        ]
    )
    config = cli.build_config(args, "acme", ["widget"])

    pr = config.pr_review_panel
    assert isinstance(pr, ReviewPanelPolicy)
    assert pr.reviewers[0].selection == AgentSpec(agent="codex")
    assert pr.reviewers[1].selection == AgentSpec(agent="claude")
    assert pr.aggregator == AgentSpec(agent="opencode", model="mimo")
    assert config.plan_review_panel is None


def test_watch_issues_requires_explicit_issues() -> None:
    """A watch requires an explicit issue scope."""
    cli = _cli()
    for argv in (["--watch-issues"], ["--watch-issues", "30"], ["--prs", "7", "--watch-issues"]):
        with pytest.raises(SystemExit) as error:
            cli.parse_args(argv)
        assert error.value.code == 2


def test_watch_issues_rejects_prs_and_non_positive_seconds() -> None:
    """A watch rejects PR scopes and values below one second."""
    cli = _cli()
    for argv in (
        ["--issues", "1", "--prs", "2", "--watch-issues"],
        ["--issues", "1", "--watch-issues", "0"],
        ["--issues", "1", "--watch-issues=-3"],
    ):
        with pytest.raises(SystemExit) as error:
            cli.parse_args(argv)
        assert error.value.code == 2


def test_watch_issues_transports_default_and_explicit_seconds(tmp_path: Path) -> None:
    """The shared parser and config builder keep the watch bound."""
    cli = _cli()
    args = cli.parse_args(["--issues", "1", "--watch-issues", "--projects-dir", str(tmp_path)])
    assert args.watch_issues == 300
    assert cli.build_config(args, "acme", ["widget"]).watch_issues == 300

    args = cli.parse_args(
        ["--issues", "1", "--watch-issues", "11", "--projects-dir", str(tmp_path)]
    )
    assert args.watch_issues == 11
    assert cli.build_config(args, "acme", ["widget"]).watch_issues == 11

    args = cli.parse_args(["--issues", "1", "--projects-dir", str(tmp_path)])
    assert args.watch_issues is None
    assert cli.build_config(args, "acme", ["widget"]).watch_issues is None
