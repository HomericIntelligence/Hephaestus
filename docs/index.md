# Hephaestus Documentation

Welcome to the official documentation for Hephaestus.

## Overview

Hephaestus is the shared utilities and tooling library for the HomericIntelligence ecosystem.

## Subpackages

- **hephaestus.agents** — Agent frontmatter, loader, runtime, stats
- **hephaestus.automation** — Issue planning / implementation / PR review pipeline
- **hephaestus.benchmarks** — Benchmark comparison and regression detection
- **hephaestus.ci** — CI helpers (precommit, workflows, docker timing)
- **hephaestus.cli** — CLI argument parsing and output formatting
- **hephaestus.config** — Explicit YAML/JSON configuration loading and merging
- **hephaestus.datasets** — Dataset downloading utilities
- **hephaestus.discovery** — Discovery of agents, skills, and code blocks
- **hephaestus.forensics** — Coredump capture and gdb post-mortem runner
- **hephaestus.git.github** — GitHub automation (PR merging, fleet sync, tidy, stats, rate limit)
- **hephaestus.io** — File I/O utilities (read, write, safe_write, scoped temporary paths, load/save data)
- **hephaestus.logging** — Enhanced logging (ContextLogger, setup_logging)
- **hephaestus.markdown** — Markdown linting, link fixing, anchor validation
- **hephaestus.nats** — NATS JetStream subscriber for event-driven workflows
- **hephaestus.observability** — Prometheus metrics, local health endpoint, and alert transitions
- **hephaestus.prompts** — Packaged Jinja prompt catalog and CLI override support
- **hephaestus.resilience** — Circuit breaker + retry + subprocess resilience primitives
- **hephaestus.scripts_lib** — Standalone consistency-check scripts (CLI table, version)
- **hephaestus.system** — System information collection
- **hephaestus.utils** — General utility functions (slugify, retry, subprocess and git helpers)
- **hephaestus.validation** — README, schema, and structural validation
- **hephaestus.version** — Version management (hatch-vcs + consistency checks)

## API Reference

Auto-generated API documentation is published to GitHub Pages on every release:

- **Browse online:** <https://homericintelligence.github.io/Hephaestus/>

The published reference covers full function signatures, docstrings, and type
annotations for documented first-level subpackages, excluding the
`hephaestus.automation` product layer and the package's 62 CLI entry points,
regenerated from the released package via [pdoc](https://pdoc.dev/).

CLI usage and option details are available
through each command's `--help` output.

To build the same reference locally (output to the git-ignored `docs/api/`):

```bash
just docs        # outputs to docs/api/
```

## Setup

See the [README](../README.md) for installation and development setup instructions.

- [Queue Architecture](architecture.md) — Stage ownership, source proof, journals, and bounded recovery
- [Service-Owned Temporary Files](scoped-file-lifecycle.md) — Temporary path ownership, cleanup, handoff, and retained-resource boundaries
- [Factory Mesh Worker](factory-worker.md) — Long-lived role worker for Agamemnon factory dispatches
- [Queue Cutover](adr/0050-queue-owned-automation-cutover.md) — Current commands and stopped-owner migration
- [MCP Integration Posture](mcp.md) — Capability boundary, alternative integration contracts, and project-scoped `.mcp.json` change control
- [NATS JetStream Configuration](nats.md) — TLS, bounded redelivery, durable failure storage, consumer migration, and replay for `hephaestus.nats`
- [Observability: metrics, alerts, and SLOs](observability.md) — Automation pipeline metric catalog, alert ownership, and SLOs
- [Operations Runbooks](runbooks/index.md) — Operator recovery procedures for the automation pipeline (loop crash, corrupted worktree, review-panel recovery, queue merge stall, quota exhaustion)
- [Performance Testing](performance-testing.md) — Status of the removed bounded worker-pool load lane, the surviving `performance` marker, and how to reintroduce a lane
- [Contract Testing](contract-testing.md) — Opt-in authenticated GitHub and agent end-to-end contract coverage
- [Environment Variables](environment-variables.md) — Exact runtime registry,
  rationale, and deny-by-default enforcement policy
- [Model Configuration](ifm-models.md) — Tool selection, literal model names,
  `MODEL[:EFFORT]`, and OpenCode, Pi, and inference-server setup
- [Localization Boundary](localization.md) — English fallback, scoped catalogs,
  and the machine-readable output exclusion
- [Privacy, Retention, and Deletion Policy](../PRIVACY.md) — data inventory, retention periods, deletion procedures, and GDPR contact (issue #2175)
- [Third-Party Services](third-party-services.md) — Vendor inventory, responsibility split, and availability expectations for GitHub, PyPI, and agent providers (issue #2177)
- [Documentation Maintenance](documentation-maintenance.md) — Living-doc scope,
  source ownership, review triggers, and automated currency checks
- [ASD-STE100 Writing Standard](asd-ste100.md) — Required writing policy,
  scope, principles exception, and official sources

## Startup update notices

A console entry point may call
`hephaestus.version.update_check.check_for_updates()` when it starts work. The
helper compares the installed version with the latest stable release from the
package index. It uses package-version ordering and a two-second network
timeout. When an update exists, the helper writes one notice to stderr. The
notice names the active interpreter and gives a command that updates that
installation. The helper does not install a package.

The helper runs at CLI startup, not at library import. It skips development,
editable, and uninstalled checkouts. An index failure, a timeout, or a malformed
response produces no notice and does not change the exit code. The automation
console scripts call the helper through
`hephaestus.cli.automation_entry`. Other console scripts may call the same
helper at their entry point.

## Contributing

See [CONTRIBUTING.md](../CONTRIBUTING.md) for guidelines.
