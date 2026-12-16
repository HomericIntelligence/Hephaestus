# Contributing to Hephaestus

Thank you for considering contributing to Hephaestus! We welcome contributions from the community.

## Code of Conduct

This project follows the [HomericIntelligence Code of Conduct](CODE_OF_CONDUCT.md). By participating, you are expected to uphold this code.

## Your first day

New here? This is the shortest path from a fresh clone to a merged PR. Each step
links to the full section below.

1. **Set up the environment** ([Development Setup](#development-setup)) — install
   uv, then `just bootstrap` (one command: deps + editable install + pre-commit
   hooks).
2. **Confirm the toolchain works** — run `just check` (lint + format-check +
   typecheck) and `just test`. Green here means your machine is ready. It is
   not evidence for a later branch change.
3. **Pick an issue** ([Code Contributions](#code-contributions)) — pick or open a
   GitHub issue, then create a branch. The recommended name is
   `<issue-number>-<description>`; other valid Git branch names are permitted.
4. **Make the change test-first** ([Testing](#testing)) — write a failing test,
   make it pass, and run each new or changed test before you create the PR. Keep
   coverage at the configured floor in
   [`pyproject.toml`](pyproject.toml) while working toward the target in
   [`AGENTS.md`](AGENTS.md).
5. **Open the PR** ([Pull Request Process](#pull-request-process)) — use a
   Conventional Commit PR title, sign every commit (`git commit -S`), put
   `Closes #<issue-number>` on its own line in the body, and keep auto-merge
   disabled. `pr_review` runs a review panel with two to four reviewer slots
   and one separate aggregator session. The host publishes one canonical
   mono-review, applies labels, decides thread outcomes, and controls merge.
   Reviewer and aggregator output and grades are not authorization. The host applies
   `state:implementation-go` only when the aggregate verdict is `GO`, no review
   thread is unresolved, and the current content is covered. Coverage is
   private routing state, not an attestation or merge proof, and there is no
   exact-head merge gate. `merge_wait` checks current coverage, arms GitHub
   native auto-merge, and waits for the merge. A residual auto-merge race
   remains after the host coverage check. Normal review may collect CI/CD
   evidence as context, but the loop does not change CI/CD. Required CI/CD
   checks are the merge contract. Do not enable auto-merge manually.

If anything in steps 1–2 fails, see [Platform Support](#platform-support) for
the supported Python versions and platform-specific test behavior.

## Planning artifacts

Before opening a PR, locate the work in:

- [`docs/ROADMAP.md`](docs/ROADMAP.md) — current and planned releases.
- [`docs/DEFINITION_OF_DONE.md`](docs/DEFINITION_OF_DONE.md) — the
  completion bar every PR is reviewed against.
- [`docs/TECH_DEBT.md`](docs/TECH_DEBT.md) — debt-tracking convention
  and `wontfix` gate.
- [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/) — bug and
  feature templates.
- [`.github/pull_request_template.md`](.github/pull_request_template.md)
  — the PR scaffolding (`Closes #N` line is enforced by the
  `pr-policy` CI gate).
- [`docs/documentation-maintenance.md`](docs/documentation-maintenance.md) —
  ownership, sources, review triggers, and automated guards for living docs.

Hephaestus uses trunk-based development: create one short-lived feature
branch per issue, open a pull request, squash-merge it back to `main`, and cut
releases from signed `vX.Y.Z` tags; there are no release branches.

Keep PRs small: prefer one issue per PR so each change can be reviewed
and reverted independently. As a rough guide, aim to keep PRs under
~500 changed lines (XS <10 · S <50 · M <250 · L <500 · XL 500+); split
larger PRs unless the change is inherently atomic. Every PR is reviewed
against the [Definition of Done](docs/DEFINITION_OF_DONE.md). Releases
are cut on demand by pushing a signed `vX.Y.Z` git tag (see
[`docs/RELEASING.md`](docs/RELEASING.md)).

## How to Contribute

### Reporting Bugs

- Use the GitHub issue tracker
- Describe the bug clearly
- Include steps to reproduce
- Mention your environment (OS, Python version, etc.)

### Suggesting Enhancements

- Use the GitHub issue tracker
- Explain the enhancement in detail
- Provide use cases
- If possible, suggest implementation approaches

### Code Contributions

1. Open (or pick up) a GitHub issue describing the change.
2. Create a feature branch. Prefer `<issue-number>-<description>`. This format
   is optional; another valid Git branch name needs no exception or rename.
3. Make your changes.
4. Write/update tests.
5. Run each new or changed test and make sure that it passes.
6. Update documentation.
7. Submit a pull request — see [Pull Request Process](#pull-request-process) below.

## Development Setup

1. Install uv: <https://uv.sh/install/>
2. Clone your fork
3. Configure the canonical project repository as `upstream`. If the remote is
   absent, run:

   ```bash
   git remote add upstream https://github.com/HomericIntelligence/Hephaestus.git
   ```

   Then verify the URL:

   ```bash
   git remote get-url upstream
   ```

   If the command returns a different URL, run:

   ```bash
   git remote set-url upstream https://github.com/HomericIntelligence/Hephaestus.git
   ```

4. Bootstrap the project (installs deps, the editable package, and pre-commit
   hooks in one step): `just bootstrap`

   `just bootstrap` wraps `uv sync` and `uv run pre-commit install`. If you do
   not have [`just`](https://just.systems/) installed, run those two commands
   manually instead.
5. Run project commands through the managed environment, for example `just test`.
6. Before pushing, run the fast quality gate: `just check`
   (lint + format-check + typecheck). Run `just --list` to see every recipe.

### Secret-scanning failures

The mandatory `gitleaks` pre-commit hook scans every staged change with generic
secret rules, even when the optional operator-local `.heph-private-denylist`
does not exist. Handle a finding as follows:

1. Treat it as a real credential first: remove it from the change and rotate or
   revoke it if it was ever usable.
2. For synthetic fixtures or examples, replace the value with a placeholder
   that cannot be mistaken for a credential.
3. If an exact non-secret value must remain, add `gitleaks:allow` only to that
   specific line and explain the exception in the pull request. Do not use
   `SKIP=gitleaks` or `--no-verify`.
4. If the pinned scanner release has a tool-wide regression, roll both the
   pre-commit revision and the CI image back to the previous known-good
   Gitleaks release in a reviewed PR while keeping the hook enabled. Remove
   temporary line-scoped exceptions after the regression is resolved.

### Platform Support

Hephaestus supports Linux and macOS. Windows is unsupported for development,
installed packages, and automation. Feature-specific host requirements still apply.

| Install path                        | Platforms supported                    | Python      |
| ----------------------------------- | -------------------------------------- | ----------- |
| `uv sync` (development) | Linux, macOS | 3.13 (see `requires-python` in `pyproject.toml`) |
| `pip install HomericIntelligence-Hephaestus` (wheel) | Linux, macOS | 3.13 (see `requires-python` in `pyproject.toml`) |

Platform notes:

- Use `uv sync` for the editable checkout and default development groups on
  Linux or macOS. Support from uv or Python does not extend Hephaestus support.
- Required CI currently runs on Linux. Report the actual host for platform
  verification; Linux results do not establish native macOS results.
- The pure-Python wheel uses the same Python range. Successful installation
  does not establish support for another operating system.

This is a breaking support-policy change. Move Windows workloads to a supported
Linux or macOS host. Native Windows cleanup, execution paths, and qualification
are no longer maintained. Windows-style input rejection and CRLF handling remain
where supported hosts require them. Do not infer Windows support from those checks.

### The `build/` directory

`build/` is gitignored **automation scratch**, not packaging output. The
automation loop writes work reports, loop logs, and audit artifacts there
(see `hephaestus/automation/loop_runner.py`). Despite the name, no build or
distribution artifacts come from it — the sdist `only-include` allowlist in
`pyproject.toml` excludes it. Never `git add` anything under `build/`; the
`check-build-dir-untracked` pre-commit hook enforces this (issue #1214). To
clear local scratch, stop any running automation loop first, then
`git clean -fdX build/` (removes only ignored files).

## Code Style

We follow these style guidelines:

- Python code: Formatted and linted with [Ruff](https://docs.astral.sh/ruff/)
- Type hints: Required for all public functions (enforced by mypy strict mode)
- Line length: 100 characters
- Target Python: 3.13
- English technical prose: Follow the
  [ASD-STE100 writing standard](docs/asd-ste100.md)

Run the development tools:

```bash
uv run ruff format hephaestus scripts tests
uv run ruff check hephaestus scripts tests
```

## Testing

All contributions must include appropriate tests:

- Unit tests for new functionality
- Integration tests for complex features
- Maintain or improve code coverage

Before you create a pull request, run each new or changed test. Use the narrowest
pytest command that collects all tests that your change adds or revises. Check
the pytest summary to make sure that the command collected those tests. For
example:

```bash
uv run pytest --override-ini="addopts=" tests/unit/utils/test_general_utils.py -v
```

The override clears the default fast selection so the named tests can run.
Use the paths for your changed tests. `just test` runs the fast selection used by pre-commit and pull-request
CI. Nightly CI runs the remaining functional, package, shell, and coverage
tests.

### Change verification

For a manual contribution, use this verification sequence:

1. Run focused tests during implementation. Agents must use test-only
   subagents for these checks.
2. Verify the canonical target remote and fetch its current `main` branch.
   Record the feature branch start commit as the local review base. A later
   target-branch advance does not change that recorded base.
3. Rebase only for an actual conflict, a necessary dependency, or an explicit
   request. If a rebase is necessary, use `git rebase -S <verified-target>`.
   Keep unrelated branches and worktrees unchanged.
4. Commit with `git commit -s -S`. Verify every contribution commit with
   `git verify-commit <commit>`. Require exactly one final `Signed-off-by`
   trailer that matches the commit author. A rebase must preserve these checks.
5. Require `git status --porcelain=v1 --untracked-files=all` to have no output.
   Record `git rev-parse HEAD`.
6. Run focused checks on this head. Select tests for the affected behavior and
   each new or changed test. Use locked pytest commands with explicit paths or
   node IDs and `--override-ini="addopts="`. Confirm nonempty collection and
   success. For documentation-only changes, use applicable existing
   documentation checks. Do not require a complete local suite.
7. Record `git rev-parse HEAD` again. Require the same value and an empty
   `git status --porcelain=v1 --untracked-files=all` result. Record each command,
   source revision, result, and test summary.
8. After a source change, repeat the affected checks and signature and DCO
   verification for the resulting head. Do not require another rebase solely
   because a check ran or the target branch advanced.

Historical results retain their original executed revision. Do not report
those results as a new run on the current head. Any use of historical evidence
requires an explicit compatibility basis for the relevant inputs. Required CI
must still pass for the merge candidate under the current merge policy.

Record each command, branch head, result, and test summary. A hook result can
supply focused evidence only when it collected and passed the selected tests
on that head and recorded the command and result. Required PR checks provide
merge evidence. Nightly CI/CD owns full suites and coverage. A fast
PR result is not full-suite evidence. The checks in
[Your first day](#your-first-day) verify a new development environment. They
do not verify a later branch change.

This manual sequence uses
[ADR-0053](docs/adr/0053-focused-local-ci-full-validation.md) and
[ADR-0055](docs/adr/0055-conditional-manual-rebases.md). The automation
loop uses the rebase policy in
[ADR-0048](docs/adr/0048-automation-rebase-triggers.md). It prepares the branch
before implementation and does not do a routine final rebase. An operator can
request the explicit `--rebase` path.

Source review is separate from test execution. The reviewer inspects source
and recorded evidence. Reviewer-run tests and a local review image are not
prerequisites. CI/CD results do not replace source review or authorize its GO
state. A complete local suite is not a PR-creation or merge prerequisite.

### Test environment requirements

The unit-test suite executes a small number of real subprocesses and therefore
assumes a POSIX-like development environment. Specifically:

- **`echo`, `false`, `ls`** on `PATH` — used by
  `tests/unit/utils/test_general_utils.py::TestRunSubprocess` to exercise the
  `run_subprocess()` wrapper end-to-end.
- **`git`** on `PATH` — used by `tests/unit/git/github/test_tidy.py` and
  `tests/unit/git/github/test_fleet_sync.py` to create a throwaway repository inside
  `tmp_path` with `git init -q` and `git commit --no-gpg-sign`. Each test sets
  the author and committer identity with a local `git config user.name` and
  `git config user.email`, so the tests do not depend on the contributor's
  `~/.gitconfig`.

These cases use the `requires_posix` pytest marker. Run them on a supported
Linux or macOS host with the required tools installed. Windows qualification
is not part of the test contract.

The command `bash scripts/run_ci_local.sh build` also requires `python3` and
`zstd` on `PATH`. It uses these tools to provision and extract the fixed Codex
artifact before the network-free artifact test starts.

## Documentation

- Update docstrings for code changes
- Add sections to README.md for new features
- Keep documentation clear and concise

## Version Management

The project uses **hatch-vcs dynamic versioning** — the version is derived from
git tags, not stored in a file:

- **Single source of truth**: the latest `vX.Y.Z` git tag. `pyproject.toml` declares
  `dynamic = ["version"]` with `[tool.hatch.version]` `source = "vcs"`; there is no
  static `[project].version`.
- **`pyproject.toml` has no version field** — this is intentional. A pre-commit hook
  (`check-version-single-source`) rejects a `version` field in either file.

### Releasing a new version

You do not edit a version field. A release is cut by the signed Auto Tag Release
workflow — see [`docs/RELEASING.md`](docs/RELEASING.md) for the full workflow.
`hephaestus-bump-version` is compute-only for static projects and fails closed
for hatch-vcs/tag-derived projects; it never writes `VERSION`, `pyproject.toml`,
or `hephaestus/__init__.py`.

## Dependency Updates

- **Dependabot** owns the root Python dependency lifecycle through the `uv`
  ecosystem in [`.github/dependabot.yml`](.github/dependabot.yml):
  `pyproject.toml` declarations and the committed `uv.lock`. It opens grouped
  Python dependency PRs monthly and also manages `github-actions` updates.
- Refresh the lockfile deliberately when updating dependencies:

  ```bash
  uv lock --upgrade
  uv sync
  ```

  Review and commit the resulting `uv.lock` together with any corresponding
  `pyproject.toml` change. `uv lock --check` is the CI consistency check.

### Python dependency and `uv.lock` lifecycle

`uv.lock` is committed and must remain synchronized with the dependency
declarations in `pyproject.toml`. Dependabot owns the routine monthly updates;
when changing dependencies manually, regenerate and commit `uv.lock` with the
same change:

```bash
uv lock                                  # resolve declared dependency changes
uv lock --upgrade-package <name>         # upgrade one package deliberately
uv lock --upgrade                         # upgrade all packages deliberately
uv lock --check                           # verify the committed lock is fresh
```

The `uv lock --check` pre-commit hook runs for `pyproject.toml` and `uv.lock`
changes and is enforced by the required CI lint job. The check is read-only;
use one of the update commands above to refresh the lock before committing.

## Pull Request Process

The `main` branch is protected. The active `homeric-main-baseline` ruleset
blocks unsigned commits. CI's `pr-policy` gate separately enforces the issue
reference, the Conventional Commit PR title and branch subjects, and DCO
sign-offs:

1. **Reference the issue**: the PR body must contain the literal line `Closes #<n>`
   (capital `C`, no colon, on its own line). `Fixes`, `Resolves`, `closes`, and
   `Closes:` are **not** accepted.
2. **Use a Conventional Commit PR title**:
   `type(scope)!: concise description`. The title becomes the `main` subject
   when the PR is squash-merged. Every authored branch commit follows the same
   form; see the [Definition of Done](docs/DEFINITION_OF_DONE.md) for the
   narrow Git-generated exceptions and the pre-#2157 history cutover.
3. **Sign off every commit**: include a DCO `Signed-off-by` trailer, normally
   with `git commit -s -S`.

Do not enable auto-merge manually. `pr_review` runs a review panel with two to
four reviewer slots and one separate aggregator session. The reference
composition runs the slots sequentially and a full round costs at least three
agent calls. Only the aggregator produces the canonical mono-review. The host
publishes one mono-review, applies labels, decides thread outcomes, and
controls merge. Reviewer and aggregator text cannot apply a label or resolve a
thread. The host applies `state:implementation-go` only when the aggregate
verdict is `GO`, no review thread is unresolved, and the current content is
covered. Reviewer and aggregator prose, grades, and decision-shaped output are
not authorization. Coverage is private routing state, not an attestation or merge
proof, and there is no exact-head merge gate. `merge_wait` checks current
coverage, arms GitHub native auto-merge, and waits for GitHub to merge. A
residual auto-merge race remains after the host coverage check. Normal review
may collect CI/CD evidence as context, but the loop does not change CI/CD.
Required CI/CD checks are the merge contract and do not independently authorize
the loop-owned approval transition.

Before you create the PR, complete the [change-verification sequence](#change-verification).
Keep commits to logical units with
[conventional commit](https://www.conventionalcommits.org/) messages. Never
bypass pre-commit hooks with `--no-verify`. Pre-commit runs the shared fast
test selection. Focused tests supply local change evidence; CI/CD owns full
validation.

## Developer Certificate of Origin (DCO)

By contributing, you certify the [Developer Certificate of Origin 1.1](https://developercertificate.org/):
you have the right to submit the work under this project's open-source license and you agree it may be
distributed under those terms. You record that legal grant by adding a `Signed-off-by` trailer to **every**
commit:

```bash
git commit -s -S -m "type(scope): description"
```

This is **distinct** from the cryptographic signature requirement above, and both are required:

- **`-s` (`Signed-off-by:` trailer)** — the *DCO*. A legal attestation that you have the right to
  contribute the change and license it inbound to the project. It proves *provenance of the grant*.
- **`-S` (GPG/SSH signature)** — *cryptographic authorship/integrity*. It proves *who* authored the
  commit and that its contents were not tampered with. The `homeric-main-baseline` ruleset enforces `-S`.

You can set them together so you never forget:

```bash
git config commit.gpgsign true   # always -S
# add the sign-off per commit with -s (or via a prepare-commit-msg hook)
```

Both are now mechanically enforced: the `pr-policy` CI gate (Check 3) fails any PR
whose commits lack a valid `Signed-off-by: Name <email>` trailer, and the local
`dco-signoff-msg` `commit-msg` pre-commit hook rejects an un-signed-off commit
before it is created. To re-sign existing commits run:

```bash
git rebase -S --exec 'git commit --amend --no-edit -S -s' upstream/main
```

## Questions?

Feel free to ask questions in GitHub issues or discussions.
