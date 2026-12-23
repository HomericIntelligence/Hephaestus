import re
import subprocess

import hephaestus.git.runtime as git_runtime
from hephaestus.automation.github_api import prs as github_prs
from hephaestus.automation.operation_deadlines import operation_deadline_after
from hephaestus.git.gh.client import GitHubUnavailableError

from .pipeline_github_merge_mutations import PipelineGitHubMergeMutations
from .pipeline_github_transport import (
    STATE_IMPLEMENTATION_GO,
    STATE_IMPLEMENTATION_NO_GO,
    STATE_LABEL_SPECS,
    close_issue_as_covered,
    gh_call,
    github_api,
    logger,
)


class PipelineGitHubMutations(PipelineGitHubMergeMutations):
    """Own coordinator-approved non-review GitHub mutations."""

    def add_labels(self, issue_number: int, labels: list[str]) -> None:
        """Durably add labels (``gh_issue_add_labels``)."""
        if self._skip(f"add labels {labels} to #{issue_number}"):
            return
        if self._repo_slug is not None:
            self._add_labels(issue_number, labels)
            return
        github_api.gh_issue_add_labels(issue_number, labels)

    def remove_labels(self, issue_number: int, labels: list[str]) -> None:
        """Durably remove labels (``gh_issue_remove_labels``)."""
        if self._skip(f"remove labels {labels} from #{issue_number}"):
            return
        if self._repo_slug is not None:
            self._remove_labels(issue_number, labels)
            return
        github_api.gh_issue_remove_labels(issue_number, labels)

    def edit_labels(self, issue_number: int, *, add: list[str], remove: list[str]) -> None:
        """Atomically add+remove labels in a single ``gh issue edit``."""
        try:
            self._edit_labels(issue_number, add=add, remove=remove)
        except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
            raise RuntimeError(f"failed to edit labels on issue #{issue_number}: {exc}") from exc

    def _edit_labels(self, issue_number: int, *, add: list[str], remove: list[str]) -> None:
        """Execute the label mutation after the public error boundary."""
        if self._skip(f"edit labels on #{issue_number} (+{add} -{remove})"):
            return
        if self._repo_slug is not None:
            if add:
                existing = self._label_names()
                for label in add:
                    if label not in existing:
                        self._create_label(label)
                        existing.add(label)
        elif add:
            github_api._ensure_labels_exist(add)
        cmd = ["issue", "edit", str(issue_number)]
        for label in add:
            cmd.extend(["--add-label", label])
        for label in remove:
            cmd.extend(["--remove-label", label])
        if add or remove:
            (self._gh if self._repo_slug is not None else gh_call)(cmd)

    def close_issue_as_covered(self, issue_number: int, pr_number: int) -> None:
        """Close the issue as covered by a merged PR (``_review_utils``)."""
        if self._skip(f"close #{issue_number} as covered by PR #{pr_number}"):
            return
        if self._repo_slug is not None:
            self._gh(
                [
                    "issue",
                    "close",
                    str(issue_number),
                    "--comment",
                    f"Closed by merged PR #{pr_number} (Closes #{issue_number}).",
                ],
                check=False,
            )
            return
        close_issue_as_covered(issue_number, pr_number)

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> int:
        """Create one issue in the scoped repository and return its number.

        The decomposition child-creation job is the only caller. The body
        starts with the deterministic host-owned recovery marker, so an
        ambiguous create outcome is recoverable by exact marker match.

        Args:
            title: Complete issue title.
            body: Complete issue body that starts with the recovery marker.
            labels: Optional labels applied at creation.

        Returns:
            The new issue number.

        Raises:
            RuntimeError: If the accessor is not repo-scoped or the creation
                output carries no parsable issue number.

        """
        if self._repo_slug is None:
            raise RuntimeError("create issue requires a repo-scoped PipelineGitHub accessor")
        if self._skip(f"create issue {title!r}"):
            return 0
        cmd = ["issue", "create", "--title", title, "--body", body]
        for label in labels or ():
            cmd.extend(["--label", label])
        result = self._gh(cmd)
        from hephaestus.automation.github_api.issues import _parse_issue_number

        number = _parse_issue_number(result.stdout)
        if number is None:
            raise RuntimeError("issue creation returned no parsable issue number")
        return number

    def create_pr(
        self,
        issue_number: int,
        branch: str,
        title: str,
        body: str,
        *,
        strict_absence: bool = False,
    ) -> int:
        """Durably ensure the PR exists and return its number (idempotent).

        PR creation requires an explicit repository identity.

        First select and reuse an open PR on the supplied branch, then use
        ``find_pr_for_issue`` as the issue-level fallback before creating a
        PR with the *given* title/body — NOT ``pr_manager.ensure_pr_created``,
        which would discard the stage's composed body (protocol docstring).
        Dry-run returns 0 (no PR).
        """
        if self._repo_slug is None:
            raise RuntimeError("create PR requires a repo-scoped PipelineGitHub accessor")
        if type(strict_absence) is not bool:
            raise ValueError("strict_absence must be a boolean")
        if strict_absence:
            self._require_strict_pr_absence(issue_number, branch)
        else:
            open_prs = self._open_prs_for_branch(branch)
            existing_on_branch = github_api._select_open_pr_for_base(open_prs, "main")
            if existing_on_branch is not None:
                return existing_on_branch
            existing = self.find_pr_for_issue(issue_number)
            if existing:
                return existing
        if self._skip(f"create PR for #{issue_number} from {branch!r}"):
            return 0
        try:
            return self._create_pr_once(issue_number, branch, title, body, strict_absence)
        except (subprocess.SubprocessError, OSError, RuntimeError, ValueError, TypeError):
            if not strict_absence:
                raise
            # A failed create can still have reached GitHub. Never adopt its result.
            self._require_strict_pr_absence(issue_number, branch)
            raise GitHubUnavailableError("strict PR creation outcome is ambiguous") from None

    def _require_strict_pr_absence(self, issue_number: int, branch: str) -> None:
        """Reject reuse using a fresh complete branch and issue read."""
        try:
            branches = self.open_prs_for_branch(branch)
            issue_pr = self.find_pr_for_issue(issue_number)
        except (subprocess.SubprocessError, OSError, RuntimeError, ValueError, TypeError):
            raise GitHubUnavailableError("strict PR absence read failed") from None
        if branches or issue_pr is not None:
            raise RuntimeError("strict PR absence violated by an existing open PR")

    def _create_pr_once(
        self,
        issue_number: int,
        branch: str,
        title: str,
        body: str,
        strict_absence: bool,
    ) -> int:
        """Submit one create request without a PR adoption path."""
        deadline = self._operation_deadline_s or operation_deadline_after(self._gh_timeout)
        with self.operation_deadline(deadline), git_runtime.operation_deadline(deadline):
            repository = self._owner_name()
            github_api._assert_body_has_closes(body)
            github_prs._assert_branch_commits_signed(
                branch,
                base="main",
                run_git=self._run_signature_git,
                verify_commit=lambda oid: github_prs._gh_commit_is_verified(
                    oid, repository=repository, run_gh=self._deadline_gh_call
                ),
            )
            with github_api._body_file(body) as body_path:
                result = self._gh(
                    [
                        "pr",
                        "create",
                        "--head",
                        branch,
                        "--base",
                        "main",
                        "--title",
                        github_api.strip_null_bytes(title),
                        "--body-file",
                        body_path,
                    ]
                )
        raw_output = result.stdout
        if strict_absence and (
            not isinstance(raw_output, str) or getattr(result, "returncode", 0) != 0
        ):
            raise GitHubUnavailableError("strict PR creation outcome is ambiguous")
        output = raw_output.strip()
        match = re.search(r"/pull/(\d+)", output)
        if match:
            return int(match.group(1))
        if strict_absence:
            raise GitHubUnavailableError("strict PR creation outcome is ambiguous")
        logger.error("Failed to parse PR number from gh pr create output: %r", raw_output)
        raise RuntimeError(f"Failed to parse PR number from gh pr create output: {raw_output!r}")

    def _run_signature_git(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """Run one signature check in the repository under the operation bounds."""
        return git_runtime.run(
            argv,
            cwd=self._repo_root,
            check=False,
            timeout=self._operation_timeout(self._gh_timeout),
            shutdown=self._operation_shutdown,
        )

    def update_pr_body(self, pr_number: int, body: str) -> None:
        """Replace one pull request's body text through ``gh pr edit``.

        The caller edits one section of a body it read from GitHub. The edit
        must keep the pull request's exact ``Closes #N`` line: a partial or
        stale read must not drop the link that closes the issue.

        Raises:
            RuntimeError: the write needs a repository identity, or the write
                itself failed. The caller treats a refresh as evidence and
                warns, so this method reports one failure type.
            ValueError: *body* has no exact ``Closes #N`` line.

        """
        if self._repo_slug is None:
            raise RuntimeError("PR body update requires a repo-scoped PipelineGitHub accessor")
        if self._skip(f"update PR #{pr_number} body"):
            return
        deadline = self._operation_deadline_s or operation_deadline_after(self._gh_timeout)
        with self.operation_deadline(deadline), git_runtime.operation_deadline(deadline):
            github_api._assert_body_has_closes(body)
            with github_api._body_file(body) as body_path:
                try:
                    self._gh(["pr", "edit", str(pr_number), "--body-file", body_path])
                except subprocess.SubprocessError as exc:
                    raise RuntimeError(f"PR #{pr_number} body update failed: {exc}") from exc

    def mark_pr_implementation_no_go(self, pr_number: int) -> None:
        """Apply and read back exclusive ``state:implementation-no-go``."""
        if self._skip(f"mark PR #{pr_number} implementation-no-go"):
            return
        self._add_labels(pr_number, [STATE_IMPLEMENTATION_NO_GO])
        self._remove_labels(pr_number, [STATE_IMPLEMENTATION_GO])
        has_go, has_no_go = self.pr_has_implementation_state_label(pr_number)
        if has_go or not has_no_go:
            raise RuntimeError(f"PR #{pr_number} implementation-no-go label read-back failed")
        # A withdrawn approval must not merge: turn native auto-merge off.
        self.disable_auto_merge(pr_number)

    def ensure_state_labels(self) -> None:
        """Ensure the ``state:*`` label vocabulary exists on the repo.

        Repo-stage step 1 [M] (doc section 1): idempotent
        ``_ensure_labels_exist`` over the full ``state_labels`` vocabulary.
        """
        # The shared vocabulary includes the orthogonal issue-work guard.
        wanted = list(STATE_LABEL_SPECS)
        if self._skip(f"ensure state labels exist: {wanted}"):
            return
        if self._repo_slug is not None:
            existing = self._label_names()
            for label in wanted:
                if label not in existing:
                    self._create_label(label)
            return
        github_api._ensure_labels_exist(wanted)
