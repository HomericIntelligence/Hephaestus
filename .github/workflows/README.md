# GitHub Workflows

## Workflow Summary

| Workflow | Purpose | Triggers |
| --- | --- | --- |
| _required.yml | Required branch-protection checks, policy gates, fast pre-commit tests, schema, and security gates. | pull_request, merge_group, push to main |
| auto-label-needs-plan.yml | Applies `state:needs-plan` to opened or reopened issues and exposes the reusable issue-label workflow. | workflow_call, issues opened/reopened |
| auto-label-severity.yml | Reconciles `severity:*` labels from issue form content. | issues opened/edited |
| auto-tag.yml | Manually computes and pushes the next signed release tag. | workflow_dispatch |
| codex-adapter-real-host.yml | Runs clean-host Apple Silicon adapter acceptance after a fail-closed host-identity preflight. | workflow_dispatch |
| contract.yml | Opt-in authenticated GitHub and agent contract tests. | workflow_dispatch |
| linux-x86-release.yml | Runs the shared Proteus Linux x86-64 packaging dry-run on pull requests and main pushes. | pull_request, push to main |
| nightly-tests.yml | Runs the high-cost functional tests excluded from pull-request checks. | schedule, workflow_dispatch |
| performance.yml | Runs bounded worker-pool capacity, latency, and sustained-concurrency tests and retains the JSON report. | schedule, workflow_dispatch |
| publish-ci-image.yml | Builds the shared CI image once and publishes it to ghcr.io, pinned by digest, for the container jobs to pull. | workflow_call, workflow_dispatch |
| release.yml | Builds, tests, publishes, and creates releases for tags. | push tags `v*`, workflow_dispatch |
| security.yml | Runs scheduled/manual security scans and PR-time security checks for dependency-sensitive changes. | pull_request paths, schedule, workflow_dispatch |
