# Compatibility Policy

Hephaestus follows [Semantic Versioning](https://semver.org/).

- **MAJOR** version: backwards-incompatible API changes
- **MINOR** version: new backwards-compatible functionality
- **PATCH** version: backwards-compatible bug fixes

Upgrading across a major version? See the [migration guide](docs/MIGRATION.md).

## Supported Python Versions

Hephaestus supports **Python 3.13** (`requires-python = ">=3.13,<3.14"` in
`pyproject.toml`). CI exercises the package on Python 3.13. Dropping
support for a Python minor version is treated as a backwards-incompatible change and
follows the deprecation policy below.

## Queue automation cutover

Queue automation has four supported entry points: `hephaestus-automation-loop`,
`hephaestus-plan-issues`, `hephaestus-implement-issues`, and
`hephaestus-review-prs`. They share the parser in
`hephaestus.automation.pipeline_cli`. The full command accepts `--stages`.
Use `--merge-attempts` and `--max-workers`; old option aliases fail parsing.

The product import surface exposes `PipelineConfig`, `PipelineScope`,
`StageName`, and `run_pipeline` through lazy imports. Old standalone automation
owners and their persistence readers are removed. There is no automatic
conversion for retired record formats. Current plan pointers, publication
repair, issue waves, learning intents, source ownership, and reply journals
remain supported. Reply handoffs retain armed format 2 and remediation
format 3. Format 1 is not supported.

Before cutover, stop old coordinators and preserve unresolved external effects
and their local evidence. Do not run old and new owners against the same state
directory. Before rollback, stop the current coordinator and inspect all
possible effects produced after cutover. Restoring code does not prove that
replay is safe. See
[ADR-0050](docs/adr/0050-queue-owned-automation-cutover.md).

## Agent Provider Compatibility

| Provider | Selection | CI-covered platforms | Disablement |
|---|---|---|---|
| Claude | Default or explicit `--agent claude` | Linux amd64 | N/A |
| Codex | Explicit `--agent codex` or fallback after Claude | Linux amd64 | N/A |
| Pi | Explicit `--agent pi` after managed preflight | Linux amd64; Linux arm64 (`ubuntu-24.04-arm`) | `--disable-pi-automation` or omit `--agent pi` |

## Stability Tiers

Hephaestus documents subpackages with different maturity levels. Only the
**stable** subpackages below are covered by the
[deprecation policy](#deprecation-policy); **provisional** subpackages may
change without notice, even across minor versions.

### Stable

The following subpackages are part of the stable public API surface. Public symbols
(those listed in the module's `__all__` and in the per-package tables below) are
covered by the deprecation policy.

- `hephaestus` (top-level lazy re-exports)
- `hephaestus.cli`
- `hephaestus.config`
- `hephaestus.io`
- `hephaestus.logging`
- `hephaestus.system`
- `hephaestus.utils`
- `hephaestus.version`

### Provisional / internal

The following subpackages contain useful code that is **not** covered by the
stability guarantee — call them at your own risk and pin a specific version. They
may change incompatibly in a minor release.

| Subpackage | Why provisional |
|------------|-----------------|
| `hephaestus.agents` | Agent metadata schema still evolving |
| `hephaestus.automation` | Queue product with six main stages and two auxiliary stages; current-record cutover is a breaking change |
| `hephaestus.benchmarks` | Comparison API is exploratory |
| `hephaestus.ci` | CI helpers are project-specific glue, not a general API |
| `hephaestus.datasets` | Downloader URLs and on-disk layout are not contracted |
| `hephaestus.discovery` | Discovery rules for agents/skills still evolving |
| `hephaestus.forensics` | Coredump/gdb helpers depend on host platform conventions |
| `hephaestus.git.github` | GitHub utilities have provisional APIs; queue merge ownership remains in the automation product |
| `hephaestus.markdown` | Linting/fixing rules track evolving markdown conventions |
| `hephaestus.nats` | NATS subscriber surface is provisional pending real-world use |
| `hephaestus.resilience` | Retry and circuit-breaker interfaces remain provisional; queue operation budgets are separate |
| `hephaestus.validation` | Validation rules track CI policy and evolve with it |

## Console-Script Stability Tiers

The 62 console scripts registered in `[project.scripts]` are classified into one
of three tiers:

The installed script inventory is `[project.scripts]` in `pyproject.toml`.

- **Stable** — covered by the [deprecation policy](#deprecation-policy). CLI
  name, flags, exit codes, and JSON output schema (when `--json` is passed)
  are versioned API. Currently: none. Promotion criteria: dispatches to a
  Stable subpackage AND has a documented JSON output schema AND has external
  consumers outside this repo.
- **Provisional** — useful from outside but may change incompatibly in a
  minor release. Pin a specific version if you depend on one.
- **Internal** — exists for this repo's own CI/automation. May be removed
  without a deprecation notice. Listed for completeness only.

Note: the **Internal** tier applies only to console scripts; the subpackage
stability tier table above uses only Stable/Provisional. Internal CLIs may
still dispatch to a Stable subpackage — the CLI tier reflects the CLI's
own external-consumer contract, not the underlying library code.

The mapping below is the source of truth; the
`hephaestus-check-cli-tier-docs` validator (run in pre-commit and as a unit
test) fails the build if `[project.scripts]` and this table differ. Repair the
inventory or table before commit.

| CLI | Tier | Notes |
|-----|------|-------|
| `hephaestus-fleet-worker` | Provisional | Private Codex runtime, receipts, and allocation-local attachment |
| `hephaestus-fleet-build-artifacts` | Provisional | Private HTTPS reads of explicitly registered retained build logs |
| `hephaestus-mesh-worker` | Provisional | Long-lived Agamemnon factory role worker with fresh agent contexts |
| `hephaestus-automation-loop` | Provisional | Dispatches to `hephaestus.automation` (provisional subpackage) |
| `hephaestus-install-agent-isolation-adapter` | Provisional | Installs and recovers one released AppleHV Codex adapter with canonical JSON output |
| `hephaestus-install-pi-plugins` | Provisional | Installs and verifies the pinned Pi package/capability contract |
| `hephaestus-plan-issues` | Provisional | Queue scope: planning and plan review |
| `hephaestus-implement-issues` | Provisional | Queue scope: implementation, PR review, and merge wait |
| `hephaestus-review-prs` | Provisional | Queue scope: PR review |
| `hephaestus-ensure-state-labels` | Internal | Used by this repo's CI label bootstrap |
| `hephaestus-gh` | Provisional | Shell-facing wrapper around the shared `gh_call` adapter |
| `hephaestus-fleet-sync` | Provisional | Fleet-wide repo sync helper |
| `hephaestus-tidy` | Provisional | Local-branch rebase + cleanup helper |
| `hephaestus-label-severity` | Provisional | Reconciles `severity:*` label from issue-form Severity answer |
| `hephaestus-learn` | Provisional | Session-id-first learn resume; durable delivery stays queue-owned |
| `hephaestus-prepare-worktree` | Provisional | Safe isolated-worktree creation helper for workflow skills |
| `hephaestus-audit-worktrees` | Provisional | Read-only registered-worktree inventory helper for workflow skills |
| `hephaestus-remove-worktree` | Provisional | Approved clean-worktree removal helper for workflow skills |
| `hephaestus-resolve-pr` | Provisional | Resolve and validate an open pull request for workflow skills |
| `hephaestus-prepare-pr-worktree` | Provisional | Pull-request-bound repair worktree preparation with an immutable receipt |
| `hephaestus-publish-pr-worktree` | Provisional | Receipt-bound repair publication with revalidation and an exact lease |
| `hephaestus-collect-pr-evidence` | Provisional | Collect pull-request metadata, paths, and checks for workflow skills |
| `hephaestus-pr-diff-context` | Provisional | Compute stable pull-request diff lenses for workflow skills |
| `hephaestus-repository-evidence` | Provisional | Collect bounded Git history and source-pattern evidence for workflow skills |
| `hephaestus-system-info` | Provisional | Dispatches to Stable `hephaestus.system` but CLI flags still evolving |
| `hephaestus-download-dataset` | Provisional | Dataset URL/layout not contracted |
| `hephaestus-check-python-version` | Internal | Repo CI pre-commit hook |
| `hephaestus-check-test-structure` | Internal | Repo CI pre-commit hook |
| `hephaestus-check-coverage` | Internal | Repo CI coverage validator |
| `hephaestus-check-complexity` | Internal | Repo CI pre-commit hook |
| `hephaestus-filter-audit` | Provisional | Audit-output filter; useful externally |
| `hephaestus-validate-schemas` | Provisional | JSON-Schema validator |
| `hephaestus-validate-links` | Internal | Repo CI markdown link check |
| `hephaestus-check-readmes` | Internal | Repo CI README validator |
| `hephaestus-check-type-aliases` | Internal | Repo CI type-alias validator |
| `hephaestus-check-docstrings` | Internal | Repo CI docstring validator |
| `hephaestus-check-tier-labels` | Internal | Repo CI tier-label validator |
| `hephaestus-fix-markdown` | Provisional | Markdown fixer; useful externally |
| `hephaestus-audit-doc-policy` | Internal | Repo CI doc-policy auditor |
| `hephaestus-check-version-consistency` | Internal | Repo CI version-consistency check |
| `hephaestus-coredump-handler` | Provisional | Coredump capture helper |
| `hephaestus-run-under-gdb` | Provisional | gdb post-mortem helper |
| `hephaestus-check-package-versions` | Internal | Repo CI package-version check |
| `hephaestus-bump-version` | Internal | Repo release-management helper |
| `hephaestus-check-doc-config` | Internal | Repo CI doc-config validator |
| `hephaestus-check-stale-scripts` | Internal | Repo CI stale-script detector |
| `hephaestus-mypy-each-file` | Internal | Repo CI per-file mypy runner |
| `hephaestus-check-links` | Internal | Repo CI link checker |
| `hephaestus-validate-anchors` | Internal | Repo CI anchor validator |
| `hephaestus-scaffold-subpackage` | Internal | Dev scaffolding tool for new subpackages |
| `hephaestus-bench-precommit` | Internal | Repo CI pre-commit benchmark |
| `hephaestus-check-workflow-inventory` | Internal | Repo CI workflow inventory check |
| `hephaestus-validate-workflow-checkout` | Internal | Repo CI workflow checkout validator |
| `hephaestus-github-stats` | Provisional | GitHub repo-stats helper |
| `hephaestus-agent-stats` | Provisional | Agent-stats helper |
| `hephaestus-validate-agents` | Internal | Repo CI agent-frontmatter validator |
| `hephaestus-check-cli-tier-docs` | Internal | Enforces this very table; added in #766 |
| `hephaestus-check-api-table-docs` | Internal | Enforces per-symbol `__all__` documentation in COMPATIBILITY.md |
| `hephaestus-check-api-reference` | Internal | Verifies generated pdoc API reference output before Pages upload |
| `hephaestus-check-path-references` | Internal | Validates dotted module strings (patch targets, registry paths, script entries) resolve; requires subpackage pre-commit coverage |
| `hephaestus-check-unlinked-todo` | Internal | Repo CI tech-debt-marker linkage validator; added in #1492 |
| `hephaestus-check-environment-variables` | Internal | Enforces the exact deny-by-default runtime environment registry |

## Public API

The following symbols are part of the stable public API and are covered by
the deprecation policy below.

### Top-level (`hephaestus`)

| Symbol | Added | Notes |
|--------|-------|-------|
| `__version__` | 0.1.0 | Package version string |
| `ContextLogger` | 0.2.0 | Logger adapter with context binding |
| `ensure_directory` | 0.1.0 | Create directory tree |
| `get_logger` | 0.1.0 | Get a configured logger instance |
| `get_system_info` | 0.3.0 | Collect system/environment information |
| `load_config` | 0.1.0 | Load YAML or JSON configuration files |
| `retry_with_backoff` | 0.1.0 | Exponential backoff retry decorator |
| `setup_logging` | 0.1.0 | Configure root logger |
| `slugify` | 0.1.0 | Convert text to URL-friendly slug |

Lazy-loaded symbols (accessible via `hephaestus.<name>`): `add_logging_args`,
`check_coverage`, `check_max_complexity`, `check_python_version_consistency`,
`check_test_structure`, `COMMAND_REGISTRY`, `confirm_action`, `create_parser`,
`detect_rate_limit`, `filter_audit_results`, `flatten_dict`, `format_output`,
`format_system_info`, `format_table`,
`get_repo_root`, `get_setting`, `human_readable_size`, `install_package`,
`load_data`, `merge_configs`, `parse_reset_epoch`, `read_file`, `register_command`,
`run_subprocess`, `safe_write`, `save_data`, `wait_until`, `write_file`, `write_secure`.

### `hephaestus.logging`

| Symbol | Added | Notes |
|--------|-------|-------|
| `ContextLogger` | 0.2.0 | Logger adapter with context binding |
| `JsonFormatter` | 0.5.0 | Structured JSON log formatter |
| `correlation_id_scope` | TBD | Context manager binding an ambient correlation ID for subprocess propagation |
| `get_current_correlation_id` | TBD | Read the current ambient correlation ID (None if unset) |
| `get_logger` | 0.1.0 | Get a configured logger instance |
| `set_correlation_id` | TBD | Set the ambient correlation ID; returns a reset Token |
| `setup_logging` | 0.1.0 | Configure root logger |

### `hephaestus.config`

| Symbol | Added | Notes |
|--------|-------|-------|
| `get_setting` | 0.1.0 | Dot-notation access to nested config dict |
| `load_config` | 0.1.0 | Load YAML/JSON config file |
| `load_yaml_config` | 0.1.0 | Load a YAML config file |
| `merge_configs` | 0.1.0 | Deep-merge multiple config dicts |
| `validate_config` | 0.1.0 | Validate a config dict against a schema |

### `hephaestus.io`

| Symbol | Added | Notes |
|--------|-------|-------|
| `ensure_directory` | 0.1.0 | Create directory tree |
| `load_data` | 0.2.0 | Deserialize JSON/YAML |
| `read_file` | 0.1.0 | Read file content |
| `safe_write` | 0.1.0 | Write with optional backup |
| `save_data` | 0.2.0 | Serialize JSON/YAML |
| `write_file` | 0.1.0 | Write file content |
| `write_secure` | 0.4.0 | Write with restrictive permissions |

### `hephaestus.utils`

| Symbol | Added | Notes |
|--------|-------|-------|
| `ThreadSafeCache` | 0.9.8 | Lock-protected TTL cache with `get_or_compute` |
| `flatten_dict` | 0.1.0 | Flatten nested dict |
| `get_repo_root` | 0.1.0 | Locate the git repository root |
| `human_readable_size` | 0.1.0 | Format byte count as human-readable string |
| `install_package` | 0.2.0 | Install a Python package at runtime via pip |
| `install_signal_handlers` | 0.3.0 | Register terminal-restoring signal handlers |
| `is_network_error` | 0.2.0 | Classify an exception as a transient network error |
| `restore_terminal` | 0.3.0 | Restore terminal state after a raw-mode session |
| `retry_on_network_error` | 0.2.0 | Retry decorator scoped to network errors |
| `retry_with_backoff` | 0.1.0 | Exponential backoff retry decorator |
| `run_subprocess` | 0.1.0 | Execute shell commands with error handling |
| `run_git` | TBD | Execute Git commands through the shared subprocess adapter with bounded timeout and network retry protection; captures text output only |
| `slugify` | 0.1.0 | Convert text to URL-friendly slug |
| `terminal_guard` | 0.3.0 | Context manager that saves/restores terminal state |

### `hephaestus.utils.git`

| Symbol | Added | Notes |
|--------|-------|-------|
| `git_branch_exists` | TBD | Check whether a local branch exists through the shared Git adapter |
| `git_config_get` | TBD | Read Git config values through the shared Git adapter |
| `git_ls_remote_contains` | TBD | Check exact advertised remote refs with retry-protected `ls-remote` |
| `git_ls_remote_sha` | TBD | Read the SHA for an exact advertised remote ref with retry-protected `ls-remote` |
| `git_push` | TBD | Push a refspec through the retry-protected shared Git adapter |
| `git_remote_url` | TBD | Read a remote URL through the shared Git adapter |
| `git_rev_list_count` | TBD | Count revisions for a revspec through the shared Git adapter |
| `git_unmerged_files` | TBD | List unresolved merge-conflict paths through the shared Git adapter |
| `GitPreLaunchError` | TBD | Raised when a `run_git` pre-launch validator stops the launch; never retried as a network failure |
| `in_git_repo` | TBD | Check whether cwd is inside a Git repository through the shared Git adapter |
| `repo_root` | TBD | Resolve the current Git repository root through the shared Git adapter |
| `run_git` | TBD | Execute Git commands through the shared subprocess adapter with bounded timeout and network retry protection; captures text output only |
| `working_tree_clean` | TBD | Check porcelain status through the shared Git adapter |

### `hephaestus.cli`

> The `Added` version for pre-1.0 symbols is a best-effort historical anchor
> (inferred from the introducing commit/PR), not an authoritative record.

| Symbol | Added | Notes |
|--------|-------|-------|
| `AGENT_SPEC_HELP` | TBD | Standard help text for unified agent-selection options |
| `AGENT_SPEC_METAVAR` | TBD | Metavar for unified agent-selection options |
| `Colors` | 0.1.0 | ANSI styles; automatic precedence is thread-local `enable()`/`disable()` → non-empty `NO_COLOR` → non-empty `FORCE_COLOR`/non-zero `CLICOLOR_FORCE` → `CLICOLOR=0` → stdout TTY detection. `auto()` restores automatic policy for the calling thread; callers must retain non-color status text or symbols. |
| `CommandRegistry` | 0.1.0 | Registry type for CLI subcommands |
| `COMMAND_REGISTRY` | 0.1.0 | Default shared `CommandRegistry` instance |
| `DRY_RUN_HELP_CAVEAT` | 0.9.0 | Standard help text appended for dry-run flags |
| `Localizer` | TBD | Immutable catalog-backed boundary for user-facing CLI text |
| `add_advise_timeout_arg` | 0.9.8 | Add an `--advise-timeout` flag to a parser |
| `add_agent_timeout_arg` | 0.9.8 | Add an `--agent-timeout` flag to a parser |
| `add_dry_run_arg` | 0.9.0 | Add a `--dry-run` flag to a parser |
| `add_follow_up_timeout_arg` | 0.9.8 | Add a `--follow-up-timeout` flag to a parser |
| `add_git_message_timeout_arg` | 0.9.8 | Add a `--git-message-timeout` flag to a parser |
| `add_github_read_cache_args` | TBD | Add `--gh-cache-ttl`/`--gh-cache-max-entries` flags for the GitHub read cache |
| `add_github_throttle_args` | 0.9.0 | Add GitHub API throttle flags to a parser |
| `add_host_verification_pyxis_image_arg` | TBD | Add the Linux Pyxis image authority flags to a parser |
| `add_json_arg` | 0.6.0 | Add a `--json` output flag to a parser |
| `add_learn_timeout_arg` | 0.9.8 | Add a `--learn-timeout` flag to a parser |
| `add_logging_args` | 0.1.0 | Add `--verbose`/`--quiet` logging flags |
| `add_role_agent_args` | TBD | Add per-step agent and loop-category selection flags |
| `add_poll_max_wait_arg` | 0.9.8 | Add a `--poll-max-wait` flag to a parser |
| `add_version_arg` | 0.1.0 | Add a `--version` flag to a parser |
| `configure_cli_logging` | 0.9.8 | Configure standard stderr-safe logging for a CLI |
| `configure_github_throttle_from_args` | 0.9.0 | Apply parsed throttle args to the GitHub client |
| `confirm_action` | 0.1.0 | Interactive yes/no confirmation prompt |
| `create_parser` | 0.1.0 | Build a standard `ArgumentParser` |
| `create_validation_parser` | 0.9.8 | Build a standardized parser for validation-style CLIs |
| `emit_json_status` | 0.6.0 | Emit a structured JSON status envelope |
| `format_output` | 0.1.0 | Format a value for human-readable output |
| `format_table` | 0.1.0 | Render rows as an aligned text table |
| `get_localizer` | TBD | Return the active context-local localizer |
| `register_command` | 0.1.0 | Decorator registering a CLI subcommand |
| `resolve_repo_root` | 0.9.8 | Return the explicit CLI repo-root arg or auto-detect it |
| `text` | TBD | Translate and format a user-facing source template |
| `using_localizer` | TBD | Select a localizer temporarily for the current context |

### `hephaestus.system`

> The `Added` version for pre-1.0 symbols is a best-effort historical anchor, not an authoritative record.

| Symbol | Added | Notes |
|--------|-------|-------|
| `format_system_info` | 0.3.0 | Format collected system info for display |
| `get_system_info` | 0.3.0 | Collect system/environment information |

### `hephaestus.version`

> The `Added` version for pre-1.0 symbols is a best-effort historical anchor, not an authoritative record.

| Symbol | Added | Notes |
|--------|-------|-------|
| `VersionManager` | 0.1.0 | Read/write/bump the project version |
| `bump_version` | 0.1.0 | Compute the next semantic version component without changing files or tags; return an integer status; accepts `dry_run` for compatibility; refuses dynamic-version projects |
| `check_package_version_consistency` | 0.1.0 | Verify installed-package versions agree |
| `check_version_consistency` | 0.1.0 | Verify project version files agree |
| `parse_version` | 0.1.0 | Parse a semantic version string |

## Deprecation Policy

1. Deprecated symbols are announced at least one minor version before removal.
2. Deprecated symbols emit a `DeprecationWarning` when called.
3. Deprecated symbols are documented in the GitHub release notes for the version that introduced the deprecation.
4. Symbols are never removed in a patch release.

## Non-Public API

Anything not listed above (including private functions prefixed with `_`,
internal modules, and non-`__all__` symbols) may change without notice between
any versions and is **not** covered by this policy.
