# Migration Guide

> **Release status:** The latest signed `vX.Y.Z` git tag is the release-status source of truth (tag-driven via hatch-vcs). See [GitHub Releases](https://github.com/HomericIntelligence/Hephaestus/releases) for published releases. **1.0 has not been released yet** — the section below is forthcoming 1.0 migration guidance. The package remains on the 0.x release line until a signed `v1.0.0` tag is published.

## Current main (unreleased)

The operational readiness wait described below is part of the released 0.10.2
behavior.

Before a request, `merge_wait` checks the exclusive `state:implementation-go`
label, open pull request state, and current content coverage. It arms GitHub
native auto-merge once and waits for GitHub to merge. The `--poll-max-wait`
option controls the readiness wait. Its default is 1,200 seconds (20 minutes).
Readiness is not authorization. There is no exact-head merge gate. A residual
auto-merge race remains after the host coverage check.

### Model effort selection

Put an effort in the applicable unified reference as
`AGENT:MODEL:THINKING`. Remove these
separate options from automation commands:

| Removed option | Replacement |
|---|---|
| `--planner-reasoning-effort EFFORT` | `--planner AGENT:MODEL:EFFORT` |
| `--reviewer-reasoning-effort EFFORT` | `--plan-reviewer AGENT:MODEL:EFFORT` |
| `--implementer-reasoning-effort EFFORT` | `--implementer AGENT:MODEL:EFFORT` |

Programmatic callers must use `PipelineConfig` and make the same change.
Move each removed `*_reasoning_effort` field into the matching stage agent
spec.

The public `MODEL_REASONING_EFFORTS` export is removed. Use
`parse_model_selection()` to separate the model and effort. The final nonempty
colon segment is the effort. For a model ID that contains a colon, add
`:default` to use the provider default.

`PI_THINKING_LEVELS` remains available. Pi uses it to validate
`defaultThinkingLevel` in its trusted settings file. Claude uses only the base
model. Codex can retry one time without an unsupported effort before it starts
work. OpenCode and Pi use their native error or fallback behavior.

### Reviewer timeout default

The reviewer job default is now 3,600 seconds. It was 1,200 seconds. One
constant, `AGENT_REVIEW_TIMEOUT`, supplies the default for
`--reviewer-timeout`, `PipelineConfig.reviewer_timeout`, and the plan-reviewer
and PR-reviewer stage jobs. An explicit `--phase-timeout` still bounds each
reviewer job below the default.

## 0.x → 1.0 (forthcoming — not yet released)

### Review panels

The v1.0 review path uses a review panel. A panel has two to four reviewer
slots and one separate aggregator session. The default panel has two
independent reviewer slots and one aggregator. The reference composition runs
the slots sequentially. Each reviewer and the aggregator use a separate
session. One logical round produces one completed aggregate and one canonical
mono-review. A full round costs at least three agent calls: two reviewers and
one aggregator. A failed reviewer retries that slot alone. A failed aggregator
retries aggregation without a second reviewer pass. A failed slot cannot reduce
the panel to one reviewer.

Reviewer and aggregator output is untrusted data. The host owns publication,
labels, thread decisions, and merge control. Reviewer or aggregator text cannot
apply a label or resolve a thread. The host publishes one canonical mono-review
for each completed round.

Review coverage compares the current pull request content with the reviewed
content. The decisions are `unchanged`, `delta`, `base_interaction`, and
`full`. Only `unchanged` can approve without a new review. A `delta` or
`base_interaction` decision needs a completed review of the changed content.
Any missing, corrupt, or incompatible record selects the conservative `full`
fallback. Coverage is private routing and recovery state. It is not an
attestation, a review proof, or a merge proof. There is no exact-head merge
gate. A residual auto-merge race remains after the host coverage check.

Compatibility and configuration rules:

- Existing public constructors and scalar stage flags remain valid.
- The new panel flags are `--plan-review-panel` and `--pr-review-panel`
  (repeat each for more members), plus `--plan-review-aggregator` and
  `--pr-review-aggregator`.
- The default panel derives two reviewer slots and one aggregator from the
  resolved scalar selection.
- The `<agent>[:<model>[:<thinking>]]` grammar is unchanged.
- A session with a different provider or model does not resume.
- The `[automation]` extra still gates the product layer.
- The current coordinator is the reference composition. External consumers use
  the versioned contracts in `hephaestus/automation/review_contracts.py` and the
  narrow ports there, not coordinator internals.

See [ADR-0079](adr/0079-review-panel-contracts-and-reference-composition.md)
and the [review-panel recovery runbook](runbooks/automation-panel-recovery.md).

### Queue automation cutover

Stop all old coordinators before you install and start the new queue owner.
Drain active work or park it with its recovery evidence. Preserve unresolved
external effects, local commits, worktrees, current journals, learning claims,
source records, and issue-wave checkpoints. Do not let old and new coordinators
use the same state directory.

Use these replacements for removed automation commands:

| Removed command | Replacement |
|---|---|
| `hephaestus-audit-prs --prs N` | `hephaestus-review-prs --prs N` |
| `hephaestus-drive-prs-green --prs N` | `hephaestus-automation-loop --prs N --stages pr_review,merge_wait` |
| hephaestus-agent-stage | Select the applicable retained command and stage scope. There is no one-operation provider command. |
| `hephaestus-merge-prs --prs N` | `hephaestus-automation-loop --prs N --stages pr_review,merge_wait` |

The retained commands are `hephaestus-automation-loop`,
`hephaestus-plan-issues`, `hephaestus-implement-issues`, and
`hephaestus-review-prs`. They use one parser. Supply comma-separated positive
identifiers with `--issues` or `--prs`. Use `--stages` only with a contiguous
sequence of the six main queue stages. Use `--merge-attempts` and
`--max-workers` in place of the removed option aliases.

Current plan pointers, publication repair records, issue-wave checkpoints,
learning intents and claims, source ownership records, reply journals, and
verification records remain supported. Reply handoffs support armed format 2
and remediation format 3. Retired commands, option aliases, and record formats
have no conversion path.

After cutover, start one retained queue command with an explicit repository and
item scope. Examine its recovery result before you increase the scope. See the
[CI driver stall runbook](runbooks/ci-driver-stall.md) for recovery checks.

Before rollback, stop the current coordinator. Examine all possible effects
from the new coordinator. Keep current journals and local evidence until each
operation has a known result. Restoring the old code does not make replay safe.

### Summary

Version 1.0 intentionally removes ambient Hephaestus environment configuration.
Every `HEPH_*` and `HEPHAESTUS_*` runtime setting is replaced by an explicit
command-line option, typed configuration field, or internal job value. Old
variables are not read for compatibility or warnings; setting one has no effect.

The stable `merge_with_env()` and `get_proj_root()` APIs are also removed. This
is a major-version break: configuration is now resolved once at a CLI boundary
and passed explicitly through library and automation calls.

### Upgrade checklist

1. **Widen your version pin.** If you pinned `homericintelligence-hephaestus` with an
   upper bound of `<1`, change it to `<2` so you receive 1.x releases:

   ```toml
   # pyproject.toml or pyproject.toml
   "homericintelligence-hephaestus>=1.0,<2"
   ```

2. Replace `merge_with_env()` with `load_config()` plus `merge_configs()` using
   explicitly parsed command-line overrides.

3. Replace `get_proj_root(name)` with `get_repo_root()` for the current checkout,
   an owning command's `--repo-root` option, or an explicit `Path` argument.

4. Replace every `HEPH_*` or `HEPHAESTUS_*` setting with the corresponding CLI
   option where the operation still has an owning CLI boundary. There is no
   compatibility precedence: every old variable is ignored. The former advise,
   learn, follow-up, and outer plan-stage model/timeout variables have no modern
   queue replacement: advise/learn are host-owned Mnemosyne operations, while
   the follow-up and outer-plan subprocess paths are disconnected legacy code.

5. If you invoke live contract tests, pass `--run-contract-tests`,
   `--run-contract-agent`, `--contract-repo`, and `--contract-model` to pytest.
   CI enforcement uses `--require-cli` and `--require-pi-package-smoke`.

6. Re-run your test suite and the environment-policy validator.

### Behavioral changes to be aware of

These are bug fixes, not API changes — signatures are unchanged — but the runtime
behavior is now correct where it previously was not. If you depended on the buggy
behavior (you should not have), review these:

| Area | 0.x behavior | 1.0 behavior |
|------|--------------|--------------|
| `hephaestus.__version__` | Resolved to `"unknown"` for installed users (wrong distribution-name lookup) | Resolves to the real installed version |
| `hephaestus.io.safe_write` | Not atomic — an interrupted write could leave a partial file | Atomic: writes via a temp file + `os.replace` |
| `hephaestus.io.write_secure` | Restrictive permissions but non-atomic write | Atomic **and** `0o600`-permissioned |
| `hephaestus.git.gh.rate_limit.wait_until` | Raised `ValueError` when called from a worker thread | Safe to call from any thread |

### Removed deprecated symbols

The following previously-deprecated symbols have been **removed**. Imports such as
`from hephaestus.config import get_config_value`, `from hephaestus.utils import
retry_with_jitter`, `hephaestus.get_config_value`, and `hephaestus.retry_with_jitter`
will now raise `ImportError`/`AttributeError`. Migrate to the canonical replacements:

| Removed symbol | Replacement |
|----------------|-------------|
| `get_config_value` | `load_config()`, `merge_configs()`, then `get_setting()` |
| `merge_with_env` | `load_config()` plus `merge_configs()` with explicit CLI values |
| `get_proj_root` | `get_repo_root()`, `--repo-root`, or an explicit `Path` |
| `retry_with_jitter` | `retry_with_backoff(jitter=True, max_delay=...)` |

### Questions

If an upgrade surfaces an unexpected change in documented public-API behavior, please
[open an issue](https://github.com/HomericIntelligence/Hephaestus/issues).
