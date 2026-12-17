import json
import re
import subprocess
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from threading import Event
from typing import Any
from urllib.parse import quote

from .dependency_parser import DependencyFact, canonical_dependency_numbers
from .github_api import strip_null_bytes
from .github_api.graphql import batch_dependency_facts_query, reviewed_pr_state_query
from .github_api.issues import issue_read_error
from .pipeline_github_contract import _PipelineGitHubHost
from .pipeline_github_transport import (
    _CLOSES_ISSUE_LINE_RE,
    STATE_IMPLEMENTATION_NO_GO,
    find_merged_closing_pr,
    find_merged_pr_for_issue,
    get_pr_head_branch,
    github_api,
    has_exact_closing_line,
    has_label,
    is_implementation_go,
    issue_auto_impl_branch_name,
    logger,
)
from .review_journal import (
    CommentJournalReadError,
    IssueComment,
    PlanDiscoveryResult,
    discover_plan_from_comments,
    normalize_issue_comments,
)

_THREAD_PAGE_MAX = 100
_BRANCH_HEAD_RE = re.compile(r"[0-9a-f]{40}")
THREAD_SNAPSHOT_MAX_BYTES = 192 * 1024
_PASSING_CHECK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_PENDING_CHECK_STATES = frozenset({"PENDING", "IN_PROGRESS"})
_EARLIEST_INSTANT = datetime.min.replace(tzinfo=UTC)


def _parse_instant(value: object) -> datetime:
    """Return an aware instant for an ISO-8601 timestamp, or the earliest instant."""
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else _EARLIEST_INSTANT
    except ValueError:
        return _EARLIEST_INSTANT
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class PipelineGitHubQueries(_PipelineGitHubHost):
    """Own read-only issue, PR, plan, and review-state queries."""

    def batch_dependency_facts(
        self,
        issue_numbers: Sequence[int],
        *,
        deadline_s: float,
        shutdown: Event | None = None,
    ) -> tuple[DependencyFact, ...]:
        """Read strict issue and pull-request dependency facts in one batch."""
        if self._repo_slug is None:
            raise RuntimeError("dependency facts require a repo-scoped PipelineGitHub")
        canonical = canonical_dependency_numbers(issue_numbers)
        if not canonical:
            return ()
        remaining_s = deadline_s - time.monotonic()
        if remaining_s <= 0:
            raise subprocess.TimeoutExpired("dependency facts deadline", 0)
        owner, name = self._owner_name()
        spec = batch_dependency_facts_query(canonical, owner, name)
        variables = {f"n{index}": number for index, number in enumerate(canonical)}
        with self.operation_deadline(deadline_s, shutdown=shutdown):
            raw_facts = self._graphql_with_timeout(spec, remaining_s, **variables)
        return tuple(
            DependencyFact(
                number=fact["number"],
                typename=fact["typename"],
                state=fact["state"],
                merged=fact["merged"],
            )
            for fact in raw_facts
        )

    def _open_prs_for_branch(self, branch_name: str) -> list[tuple[int, str]]:
        """Return open PRs on ``branch_name`` without altering auto-merge."""
        try:
            return github_api._find_open_prs_for_head(branch_name, self._gh)
        except github_api.OpenPrDiscoveryIncompleteError as exc:
            raise RuntimeError(
                f"could not verify existing PR state for head {branch_name!r}"
            ) from exc

    def open_prs_for_branch(self, branch_name: str) -> list[tuple[int, str]]:
        """Read every open branch PR through the repository-scoped boundary."""
        if self._repo_slug is None:
            raise RuntimeError("complete branch PR reads require a repo-scoped accessor")
        return self._open_prs_for_branch(branch_name)

    def gh_branch_head(self, branch_name: str) -> str | None:
        """Read a branch head revision from GitHub, or ``None`` when it is absent.

        The fleet terminal check compares this external value with the
        stage-result ``headRevision``. A failed or absent read returns ``None``
        so the caller fails closed instead of trusting a local value.
        """
        try:
            owner, name = self._owner_name()
            # ``gh api`` rejects the repository selector that ``_gh`` appends
            # for repo-scoped accessors. The full repository path already
            # binds the request, so call the transport directly.
            result = self._deadline_gh_call(
                [
                    "api",
                    f"repos/{owner}/{name}/branches/{branch_name}",
                    "--jq",
                    ".commit.sha",
                ],
                timeout=self._gh_timeout,
                check=False,
            )
        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            logger.warning("branch %r: head read failed: %s", branch_name, exc)
            return None
        if result.returncode != 0:
            logger.warning(
                "branch %r: head read exited with status %s",
                branch_name,
                result.returncode,
            )
            return None
        head = (result.stdout or "").strip()
        return head if _BRANCH_HEAD_RE.fullmatch(head) else None

    def pr_changed_paths(self, pr_number: int) -> tuple[str, ...] | None:
        """Read the repository-relative paths the pull request changes.

        Returns ``None`` when the read fails or the listing is incomplete so
        the fleet terminal check can reject an unverified reservation instead
        of accepting it.
        """
        try:
            result = self._gh(
                ["pr", "view", str(pr_number), "--json", "files,changedFiles"],
                check=False,
            )
        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            logger.warning("PR #%s: changed-path read failed: %s", pr_number, exc)
            return None
        if result.returncode != 0:
            logger.warning(
                "PR #%s: changed-path read exited with status %s",
                pr_number,
                result.returncode,
            )
            return None
        try:
            payload = json.loads(result.stdout or "")
            files = payload["files"]
            changed_count = payload["changedFiles"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if (
            not isinstance(files, list)
            or type(changed_count) is not int
            or changed_count < 0
            or any(
                not isinstance(entry, dict) or not isinstance(entry.get("path"), str)
                for entry in files
            )
        ):
            return None
        # gh pr view requests at most 100 files. A shorter list than the
        # reported change count cannot prove the complete reservation.
        if len(files) != changed_count:
            logger.warning(
                "PR #%s: changed-path listing is incomplete (%s of %s)",
                pr_number,
                len(files),
                changed_count,
            )
            return None
        return tuple(entry["path"] for entry in files)

    def _find_open_pr_for_branch(self, branch_name: str) -> int | None:
        """Select the unique ``main`` target among open head PRs."""
        open_prs = self._open_prs_for_branch(branch_name)
        return github_api._select_open_pr_for_base(open_prs, "main")

    def _verified_open_pr_head_branch(self, pr_number: int, issue_number: int) -> str:
        """Return the nonblank head branch of an open fallback PR or fail closed."""
        try:
            result = self._gh(["pr", "view", str(pr_number), "--json", "headRefName"])
            stdout = result.stdout
            if not isinstance(stdout, str) or not stdout.strip():
                raise ValueError("empty PR-head response")
            data = json.loads(stdout)
            if not isinstance(data, dict):
                raise ValueError("PR-head response was not an object")
            head_ref_name = data.get("headRefName")
            if not isinstance(head_ref_name, str) or not head_ref_name.strip():
                raise ValueError("PR-head response omitted a usable head")
        except (AttributeError, OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"could not verify existing PR state for issue #{issue_number}"
            ) from exc
        return head_ref_name.strip()

    def _find_pr_on_branch(self, branch_name: str, state: str, issue_number: int) -> int | None:
        """Return one validated non-open PR on the canonical issue branch."""
        result = self._gh(
            [
                "pr",
                "list",
                "--head",
                branch_name,
                "--state",
                state,
                "--json",
                "number",
                "--limit",
                "1",
            ]
        )
        stdout = result.stdout
        if not isinstance(stdout, str) or not stdout.strip():
            raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
        pr_data = json.loads(stdout)
        if not isinstance(pr_data, list):
            raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
        if not pr_data:
            return None
        first_pr = pr_data[0]
        if not isinstance(first_pr, dict):
            raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
        number = first_pr.get("number")
        if not isinstance(number, int) or number <= 0:
            raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
        return number

    def _find_closing_pr(self, issue_number: int, state: str) -> int | None:
        """Return a validated PR with an exact ``Closes #issue`` line."""
        result = self._gh(
            [
                "pr",
                "list",
                "--state",
                state,
                "--search",
                f"Closes #{issue_number} in:body",
                "--json",
                "number,body",
                "--limit",
                "1000",
            ]
        )
        stdout = result.stdout
        if not isinstance(stdout, str) or not stdout.strip():
            raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
        candidates = json.loads(stdout)
        if not isinstance(candidates, list) or len(candidates) >= 1000:
            raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
        matching_pr: int | None = None
        for candidate in candidates:
            if not isinstance(candidate, dict):
                raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
            body = candidate.get("body")
            number = candidate.get("number")
            if not isinstance(body, str) or not isinstance(number, int) or number <= 0:
                raise RuntimeError(f"could not verify existing PR state for issue #{issue_number}")
            if has_exact_closing_line(body, issue_number):
                if state.lower() == "open":
                    head_branch = self._verified_open_pr_head_branch(number, issue_number)
                    open_prs = self._open_prs_for_branch(head_branch)
                    if number not in {open_pr_number for open_pr_number, _base in open_prs}:
                        raise RuntimeError(
                            f"could not verify existing PR state for issue #{issue_number}"
                        )
                if matching_pr is None:
                    matching_pr = number
        return matching_pr

    def _find_pr_for_issue(self, issue_number: int, *, state: str) -> int | None:
        if state.lower() == "open":
            selected_pr = self._find_open_pr_for_branch(issue_auto_impl_branch_name(issue_number))
            if selected_pr is not None:
                return selected_pr
        return self._find_closing_pr(issue_number, state)

    def _repo_unresolved_threads(  # noqa: C901 - complete open-thread hydration is fail-closed
        self, pr_number: int
    ) -> list[dict[str, Any]]:
        """List unresolved PR review threads for this accessor's explicit repo."""
        owner, name = self._owner_name()
        spec = github_api.pipeline_unresolved_threads_page_query(owner, name, pr_number)

        def read_pr_identity() -> tuple[str, int, str, str, str, str, str, str]:
            """Read one complete immutable PR identity."""
            state = self.gh_pr_state(pr_number)
            if not isinstance(state, dict):
                raise RuntimeError("could not verify PR identity during thread traversal")
            pr_id = state.get("id")
            lifecycle = state.get("state")
            base_sha = state.get("baseRefOid")
            head_sha = state.get("headRefOid")
            base_name = state.get("baseRefName")
            auto_merge = state.get("autoMergeRequest")
            if (
                not isinstance(pr_id, str)
                or not pr_id
                or lifecycle != "OPEN"
                or not isinstance(base_sha, str)
                or not base_sha
                or not isinstance(head_sha, str)
                or not head_sha
                or not isinstance(base_name, str)
                or not base_name
                or (auto_merge is not None and not isinstance(auto_merge, dict))
            ):
                raise RuntimeError("could not verify PR identity during thread traversal")
            return (
                f"{owner}/{name}".casefold(),
                pr_number,
                pr_id,
                lifecycle,
                base_sha,
                head_sha,
                base_name,
                json.dumps(auto_merge, sort_keys=True, separators=(",", ":")),
            )

        def read_thread_ids() -> tuple[tuple[str, bool], ...]:  # noqa: C901
            """Read one complete all-thread traversal without hydrating it."""
            thread_ids: list[tuple[str, bool]] = []
            thread_id_bytes = 0
            seen: set[str] = set()
            seen_cursors: set[str] = set()
            after: str | None = None
            page_count = 0
            while True:
                if page_count >= _THREAD_PAGE_MAX:
                    raise RuntimeError("could not fetch all PR review threads")
                page_count += 1
                fields: dict[str, int | str] = {"number": int(pr_number)}
                if after is not None:
                    fields["after"] = after
                review_threads = self._graphql(spec, **fields)
                nodes = review_threads.get("nodes") if isinstance(review_threads, dict) else None
                if not isinstance(nodes, list):
                    raise RuntimeError("could not fetch all PR review threads")
                for node in nodes:
                    if not isinstance(node, dict):
                        raise RuntimeError("could not fetch all PR review threads")
                    is_resolved = node.get("isResolved")
                    thread_id = node.get("id")
                    if (
                        not isinstance(is_resolved, bool)
                        or not isinstance(thread_id, str)
                        or not thread_id
                        or thread_id in seen
                    ):
                        raise RuntimeError("could not fetch all PR review threads")
                    seen.add(thread_id)
                    thread_id_bytes += len(thread_id.encode("utf-8")) + 1
                    if thread_id_bytes > THREAD_SNAPSHOT_MAX_BYTES:
                        raise RuntimeError("could not fetch all PR review threads")
                    thread_ids.append((thread_id, is_resolved))
                    if len(thread_ids) > 10_000:
                        raise RuntimeError("could not fetch all PR review threads")
                page_info = review_threads.get("pageInfo")
                if not isinstance(page_info, dict) or not isinstance(
                    page_info.get("hasNextPage"), bool
                ):
                    raise RuntimeError("could not fetch all PR review threads")
                if not page_info["hasNextPage"]:
                    return tuple(thread_ids)
                next_cursor = page_info.get("endCursor")
                if (
                    not isinstance(next_cursor, str)
                    or not next_cursor
                    or next_cursor in seen_cursors
                ):
                    raise RuntimeError("could not fetch all PR review threads")
                seen_cursors.add(next_cursor)
                after = next_cursor

        def read_complete_snapshot() -> tuple[  # noqa: C901
            tuple[str, int, str, str, str, str, str, str],
            str,
        ]:
            """Read one complete all-thread traversal and hydrate every open thread."""
            before = read_pr_identity()
            threads: list[dict[str, Any]] = []
            snapshot_bytes = 2
            for thread_id, listed_resolved in read_thread_ids():
                if listed_resolved:
                    # The caller discards resolved threads. Record the
                    # traversal fact so the complete all-thread snapshot stays
                    # stable across two reads, but do not hydrate their
                    # comments. Only hydrated open-thread content counts
                    # against snapshot_bytes; the canonical check bounds the
                    # complete traversal.
                    threads.append({"id": thread_id, "isResolved": True})
                    continue
                # A review-thread list deliberately does not request a bounded
                # nested comments connection. Fetch the complete, paginated
                # node snapshot instead.
                snapshot = self._review_thread_snapshot(pr_number, thread_id)
                if snapshot is None:
                    raise RuntimeError(
                        f"could not fetch all comments for PR review thread {thread_id}"
                    )
                if snapshot.get("isResolved") is not listed_resolved:
                    raise RuntimeError("could not stabilize all PR review threads")
                comments = snapshot.get("comments")
                if (
                    not isinstance(comments, list)
                    or self._thread_comment_snapshot(snapshot) is None
                ):
                    raise RuntimeError(
                        f"could not fetch all comments for PR review thread {thread_id}"
                    )
                first_comment = comments[0]
                authors: list[str] = []
                review_commit_sha = ""
                for comment in comments:
                    if not isinstance(comment, dict):
                        raise RuntimeError(
                            f"could not fetch all comments for PR review thread {thread_id}"
                        )
                    author = comment.get("author")
                    if not isinstance(author, str):
                        raise RuntimeError(
                            f"could not fetch all comments for PR review thread {thread_id}"
                        )
                    if author:
                        authors.append(author)
                    if not review_commit_sha:
                        review_commit_sha = str(comment.get("review_commit_sha") or "")
                # The owning review body is not part of the thread record. One
                # review body would otherwise repeat on every comment and every
                # thread it owns and exhaust the snapshot byte cap (#3952).
                normalized = {
                    "id": thread_id,
                    "isResolved": listed_resolved,
                    "path": snapshot.get("path", ""),
                    "line": snapshot.get("line"),
                    "side": snapshot.get("side") or "RIGHT",
                    "body": first_comment.get("body", ""),
                    "author": authors[0] if authors else "",
                    "author_type": comments[0].get("author_type", "") if comments else "",
                    "authors": authors,
                    "comments": [dict(comment) for comment in comments],
                    "review_id": comments[0].get("review_id", "") if comments else "",
                    "review_commit_sha": review_commit_sha,
                    "pr_node_id": snapshot.get("pr_node_id"),
                    "pr_state": snapshot.get("pr_state"),
                }
                snapshot_bytes += (
                    len(
                        json.dumps(
                            normalized,
                            allow_nan=False,
                            separators=(",", ":"),
                            sort_keys=True,
                        ).encode("utf-8")
                    )
                    + 1
                )
                if snapshot_bytes > THREAD_SNAPSHOT_MAX_BYTES:
                    raise RuntimeError("complete PR review thread snapshot is too large")
                threads.append(normalized)
            after = read_pr_identity()
            if before != after:
                raise RuntimeError("could not stabilize PR identity during thread traversal")
            canonical = json.dumps(
                sorted(threads, key=lambda thread: str(thread["id"])),
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            if len(canonical.encode("utf-8")) > THREAD_SNAPSHOT_MAX_BYTES:
                raise RuntimeError("complete PR review thread snapshot is too large")
            return before, canonical

        first = read_complete_snapshot()
        second = read_complete_snapshot()
        if first != second or read_pr_identity() != second[0]:
            raise RuntimeError("could not stabilize all PR review threads")
        stable_threads = json.loads(second[1])
        return [thread for thread in stable_threads if thread["isResolved"] is False]

    def _repo_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        """Strictly fetch the bounded chronological issue-comment journal."""
        owner, name = (
            self._owner_name() if self._repo_slug is not None else github_api.get_repo_info()
        )
        return github_api._fetch_issue_comments_paginated(
            issue_number,
            owner=owner,
            name=name,
            call=self._deadline_gh_call,
        )

    def issue_comments(self, issue_number: int) -> list[IssueComment]:
        """Return a complete, ownership-verified issue-comment journal."""
        try:
            return normalize_issue_comments(
                self._repo_issue_comments(issue_number),
                viewer_login=self._viewer_login(),
            )
        except CommentJournalReadError:
            raise
        except Exception as exc:
            raise CommentJournalReadError(
                f"failed to read issue #{issue_number} comments: {exc}"
            ) from exc

    def gh_issue_json(self, issue_number: int) -> dict[str, Any]:
        """Fetch issue JSON (``github_api.issues.gh_issue_json``)."""
        if self._repo_slug is not None:
            try:
                result = self._gh(
                    [
                        "issue",
                        "view",
                        str(issue_number),
                        "--json",
                        "id,number,title,state,labels,body,url",
                    ]
                )
                data = json.loads(result.stdout or "{}")
            except (subprocess.SubprocessError, OSError, RuntimeError, TypeError, ValueError) as e:
                raise issue_read_error(issue_number, e) from e
            if not isinstance(data, dict):
                raise RuntimeError(f"Failed to fetch issue #{issue_number}: non-object response")
            raw_body = data.get("body")
            authority_sanitized = False
            for field in ("title", "body"):
                value = data.get(field)
                if isinstance(value, str):
                    cleaned = github_api.strip_null_bytes(value)
                    authority_sanitized = authority_sanitized or cleaned != value
                    data[field] = cleaned
            if authority_sanitized:
                data["authoritySanitized"] = True
            if isinstance(raw_body, str):
                data["bodyDigest"] = github_api.issue_body_digest(raw_body)
            return data
        return github_api.gh_issue_json(issue_number)

    def find_merged_closing_pr(self, issue_number: int) -> int | None:
        """Return the merged PR closing this issue (``_review_utils``)."""
        if self._repo_slug is not None:
            return self._find_pr_for_issue(issue_number, state="merged")
        return find_merged_closing_pr(issue_number)

    def find_merged_pr_for_issue(self, issue_number: int) -> int | None:
        """Return the merged PR for this issue (tri-state seeding lookup)."""
        if self._repo_slug is not None:
            return self._find_pr_for_issue(issue_number, state="merged")
        return find_merged_pr_for_issue(issue_number)

    def find_pr_for_issue(self, issue_number: int) -> int | None:
        """Return the selected open PR for the issue's branch or exact closing line."""
        return self._find_pr_for_issue(issue_number, state="open")

    def find_issue_for_pr(self, pr_number: int) -> int | None:
        """Return the PR's linked issue from its exact ``Closes #N`` body line."""
        try:
            result = self._gh(["pr", "view", str(pr_number), "--json", "body"], check=False)
            data = json.loads(result.stdout or "{}")
        except Exception as exc:
            logger.warning("PR #%s: linked issue read failed: %s", pr_number, exc)
            return None
        body = str(data.get("body") or "")
        match = _CLOSES_ISSUE_LINE_RE.search(body)
        if match is None:
            logger.warning("PR #%s: no exact Closes #N line found for PR-scope seeding", pr_number)
            return None
        return int(match.group(1))

    def discover_plan(self, issue_number: int) -> PlanDiscoveryResult:
        """Discover the actor-owned canonical plan without inventing absence."""
        try:
            return discover_plan_from_comments(self.issue_comments(issue_number))
        except CommentJournalReadError as exc:
            logger.warning("Issue #%s: plan discovery failed: %s", issue_number, exc)
            return PlanDiscoveryResult.read_error(exc)

    def get_pr_head_branch(self, pr_number: int) -> str | None:
        """Return the PR's head branch (``_review_utils.get_pr_head_branch``)."""
        if self._repo_slug is not None:
            try:
                result = self._gh(
                    ["pr", "view", str(pr_number), "--json", "headRefName"],
                    check=False,
                )
                data = json.loads(result.stdout or "{}")
                value = data.get("headRefName") if isinstance(data, dict) else None
                return str(value) if value else None
            except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError):
                return None
        return get_pr_head_branch(pr_number)

    def pr_head_is_writable(self, pr_number: int) -> bool:
        """Return whether the PR head belongs to this repository's origin.

        The automation loop may review a fork PR from ``refs/pull/N/head``,
        but it cannot safely push an address commit there through the base
        repository's ``origin``. Any missing or malformed repository identity
        fails closed.
        """
        if self._repo_slug is None or self.repo is None:
            return False
        try:
            result = self._gh(
                ["pr", "view", str(pr_number), "--json", "headRepository,headRepositoryOwner"],
                check=False,
            )
            data = json.loads(result.stdout or "{}")
        except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        repository = data.get("headRepository")
        owner = data.get("headRepositoryOwner")
        repo_name = repository.get("name") if isinstance(repository, dict) else repository
        owner_login = owner.get("login") if isinstance(owner, dict) else owner
        return (
            isinstance(repo_name, str)
            and isinstance(owner_login, str)
            and repo_name.casefold() == self.repo.casefold()
            and owner_login.casefold() == self.org.casefold()
        )

    def get_pr_body(self, pr_number: int) -> str:
        """Return the pull request's current body text.

        Raises:
            RuntimeError: GitHub did not answer with a body object. The caller
                warns and continues rather than inventing a body.

        """
        if self._skip(f"read PR #{pr_number} body"):
            return ""
        try:
            result = self._gh(
                ["pr", "view", str(pr_number), "--json", "body"],
                check=False,
            )
            data = json.loads(result.stdout or "{}")
        except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"PR #{pr_number} body read failed: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"PR #{pr_number} body read returned no object")
        return str(data.get("body") or "")

    def _require_stage_repository(self, repository: str) -> None:
        """Reject a stage-publication read outside the configured repository."""
        if repository != self._repo_slug:
            raise ValueError(f"stage publication repository does not match: {repository}")

    def branch_head(self, repository: str, branch: str) -> str:
        """Return one validated branch head for stage-publication verification."""
        self._require_stage_repository(repository)
        encoded_branch = quote(branch, safe="")
        response = self._gh(
            [
                "api",
                f"repos/{repository}/branches/{encoded_branch}",
                "--jq",
                ".commit.sha",
            ],
            check=False,
            with_repo=False,
        )
        if response.returncode != 0:
            raise RuntimeError(response.stderr.strip() or "GitHub branch read failed")
        head = response.stdout.strip()
        if len(head) != 40 or any(character not in "0123456789abcdef" for character in head):
            raise ValueError("GitHub branch head is not a full lowercase SHA")
        return head

    def is_ancestor(self, repository: str, ancestor: str, descendant: str) -> bool:
        """Return whether the admitted revision is an ancestor of the PR base."""
        self._require_stage_repository(repository)
        response = self._gh(
            [
                "api",
                f"repos/{repository}/compare/{ancestor}...{descendant}",
                "--jq",
                ".status",
            ],
            check=False,
            with_repo=False,
        )
        if response.returncode != 0:
            raise RuntimeError(response.stderr.strip() or "GitHub compare read failed")
        status = response.stdout.strip()
        if status not in {"ahead", "behind", "diverged", "identical"}:
            raise ValueError("GitHub compare status is invalid")
        return status in {"ahead", "identical"}

    def _stage_pr_metadata(self, repository: str, number: int, *, review: bool) -> dict[str, Any]:
        """Read one complete PR identity through the bounded repository transport."""
        self._require_stage_repository(repository)
        fields = "baseRefName,baseRefOid,body,headRefName,headRefOid,number,state,url"
        if review:
            fields = f"id,title,{fields}"
        response = self._gh(
            ["pr", "view", str(number), "--json", fields],
            check=False,
        )
        if response.returncode != 0:
            raise RuntimeError(response.stderr.strip() or "GitHub pull request read failed")
        payload = json.loads(response.stdout)
        if not isinstance(payload, dict):
            raise ValueError("GitHub pull request response must be an object")
        base = payload.get("baseRefOid")
        head = payload.get("headRefOid")
        base_branch = payload.get("baseRefName")
        head_branch = payload.get("headRefName")
        body = payload.get("body")
        state = payload.get("state")
        url = payload.get("url")
        if (
            not isinstance(base, str)
            or len(base) != 40
            or any(character not in "0123456789abcdef" for character in base)
            or not isinstance(head, str)
            or len(head) != 40
            or any(character not in "0123456789abcdef" for character in head)
            or not isinstance(base_branch, str)
            or not base_branch
            or not isinstance(head_branch, str)
            or not head_branch
            or not isinstance(state, str)
            or not state
            or not isinstance(url, str)
            or not url
            or (body is not None and not isinstance(body, str))
            or (review and state.upper() != "OPEN")
        ):
            raise ValueError("GitHub pull request response has invalid publication fields")
        if review and (
            not isinstance(payload.get("id"), str) or not isinstance(payload.get("title"), str)
        ):
            raise ValueError("GitHub pull request response has invalid review fields")
        return payload

    def pull_request(self, repository: str, number: int) -> dict[str, Any]:
        """Return the PR publication fields used by stage verification."""
        payload = self._stage_pr_metadata(repository, number, review=False)
        return {
            "number": number,
            "base": payload["baseRefOid"],
            "baseRefName": payload["baseRefName"],
            "baseRefOid": payload["baseRefOid"],
            "body": payload.get("body") or "",
            "headRefName": payload["headRefName"],
            "headRefOid": payload["headRefOid"],
            "state": payload["state"],
            "url": payload["url"],
        }

    def stage_pr_review_context(self, repository: str, number: int) -> dict[str, Any]:
        """Bind a real PR diff to one unchanged exact head and base."""
        before = self._stage_pr_metadata(repository, number, review=True)
        response = self._gh(["pr", "diff", str(number)], check=False)
        if response.returncode != 0:
            raise RuntimeError(response.stderr.strip() or "GitHub pull request diff failed")
        diff = response.stdout
        paths = self.changed_paths(repository, number)
        after = self._stage_pr_metadata(repository, number, review=True)
        if before != after:
            raise RuntimeError("GitHub pull request changed during the exact-head read")
        return {
            "pr_node_id": before["id"],
            "pr_title": strip_null_bytes(before["title"]),
            "pr_description": strip_null_bytes(before.get("body") or ""),
            "pr_head_sha": before["headRefOid"],
            "pr_head_branch": before["headRefName"],
            "pr_base_sha": before["baseRefOid"],
            "pr_base_branch": before["baseRefName"],
            "pr_diff": diff,
            "changed_paths": paths,
            "headRefOid": before["headRefOid"],
            "headRefName": before["headRefName"],
            "baseRefOid": before["baseRefOid"],
            "baseRefName": before["baseRefName"],
            "body": before.get("body") or "",
            "state": before["state"],
            "url": before["url"],
        }

    def changed_paths(self, repository: str, number: int) -> tuple[str, ...]:
        """Return every changed path reported by the PR diff."""
        self._require_stage_repository(repository)
        response = self._gh(
            ["pr", "diff", str(number), "--name-only"],
            check=False,
        )
        if response.returncode != 0:
            raise RuntimeError(response.stderr.strip() or "GitHub pull request diff failed")
        return tuple(line for line in response.stdout.splitlines() if line)

    def pr_has_implementation_state_label(self, pr_number: int) -> tuple[bool, bool]:
        """Return the exclusive implementation-state label flags."""
        try:
            result = self._gh(
                ["pr", "view", str(pr_number), "--json", "labels"],
                check=False,
            )
            data = json.loads(result.stdout or "{}")
            labels = self._label_names_from_payload(data if isinstance(data, dict) else {})
        except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError):
            return (False, False)
        return is_implementation_go(labels), has_label(labels, STATE_IMPLEMENTATION_NO_GO)

    def _unresolved_threads(self, pr_number: int) -> list[dict[str, Any]]:
        """Fetch unresolved threads through the complete repo-scoped GraphQL view.

        Fail-closed: a fetch error (subprocess, JSON, or GraphQL error)
        propagates to the caller on BOTH paths (#1868). The pipeline
        coordinator already isolates a raised exception to the single
        work item mid-step (routes it to finished(fail)) rather than
        crashing the run, so failing closed here costs one item, not a
        silent GO on unreviewed open threads.
        """
        if self._repo_slug is None:
            raise RuntimeError("review-thread operations require a repo-scoped PipelineGitHub")
        return self._repo_unresolved_threads(pr_number)

    def list_unresolved_review_threads(self, pr_number: int) -> list[dict[str, Any]]:
        """Return complete current snapshots for every unresolved review thread."""
        return self._unresolved_threads(pr_number)

    def reviewed_pr_state(self, pull_request_id: str) -> dict[str, Any] | None:
        """Read one PR node through the validated GraphQL transport."""
        try:
            return self._graphql(reviewed_pr_state_query(pull_request_id), id=pull_request_id)
        except (subprocess.SubprocessError, RuntimeError, OSError, ValueError):
            return None

    def gh_pr_state(self, pr_number: int) -> dict[str, Any] | None:
        """Read PR identity, revisions, lifecycle, base, and native auto-merge state.

        Return None if the read fails. This record supplies structural review
        evidence, not merge authority. Required checks use a separate read.
        """
        try:
            result = self._gh(
                [
                    "pr",
                    "view",
                    str(pr_number),
                    "--json",
                    "id,state,headRefOid,baseRefOid,mergedAt,mergeCommit,baseRefName,"
                    "autoMergeRequest",
                ]
            )
            data = json.loads(result.stdout or "{}")
            return data if isinstance(data, dict) else None
        except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            logger.warning("PR #%s: gh_pr_state read failed: %s", pr_number, exc)
            return None

    def gh_pr_merge_readiness(self, pr_number: int) -> dict[str, Any] | None:
        """Read operational readiness before a conditional normal merge.

        This read classifies whether GitHub declined an otherwise valid merge
        because the PR is not ready, rather than treating CI/CD state as a
        separate source of merge authority.
        """
        try:
            result = self._gh(
                [
                    "pr",
                    "view",
                    str(pr_number),
                    "--json",
                    "state,headRefOid,mergedAt,baseRefName,autoMergeRequest,mergeable,mergeStateStatus",
                ]
            )
            data = json.loads(result.stdout or "{}")
            return data if isinstance(data, dict) else None
        except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            logger.warning("PR #%s: merge readiness read failed: %s", pr_number, exc)
            return None

    def gh_pr_failing_check_names(self, pr_number: int) -> list[str] | None:
        """Read the names of required checks GitHub reports as failing.

        This read classifies why an armed pull request cannot merge. It does not
        grant merge authority. GitHub keeps historical runs for the same check
        name, so the rollup can hold an old failure next to the current run. Only
        the newest run of each name decides the result. A ``SUCCESS``,
        ``NEUTRAL``, or ``SKIPPED`` conclusion is not failing. A latest check
        run with no conclusion still runs and is not failing. A legacy status
        context passes on ``SUCCESS``, ``NEUTRAL``, or ``SKIPPED`` state, and
        its ``PENDING`` and ``IN_PROGRESS`` states are not failing. An
        unreadable response returns ``None`` so a failed read never reports a
        failing check.
        """
        try:
            result = self._gh(["pr", "view", str(pr_number), "--json", "statusCheckRollup"])
            data = json.loads(result.stdout or "{}")
        except (subprocess.SubprocessError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            logger.warning("PR #%s: check status read failed: %s", pr_number, exc)
            return None
        rollup = data.get("statusCheckRollup") if isinstance(data, dict) else None
        if not isinstance(rollup, list):
            return None
        failing: set[str] = set()
        for name, conclusion, status_timestamp in self._newest_check_runs(rollup).values():
            if conclusion is None:
                continue
            logger.debug(
                "PR #%s: check %r conclusion %s status_timestamp %s",
                pr_number,
                name,
                conclusion,
                status_timestamp,
            )
            if conclusion not in _PASSING_CHECK_CONCLUSIONS:
                failing.add(name)
        return sorted(failing)

    @staticmethod
    def _newest_check_runs(
        rollup: Sequence[object],
    ) -> dict[str, tuple[str, str | None, str | None]]:
        """Reduce a status rollup to the newest entry of each check name.

        Returns ``name -> (name, conclusion, status timestamp)``. Check runs
        use ``completedAt`` as the status timestamp and order by ``startedAt``
        then ``completedAt``. Legacy status contexts use and order by
        ``createdAt``. An entry with no parseable order value cannot replace
        one that has a later order.
        """
        newest: dict[str, tuple[str, str | None, str | None]] = {}
        newest_order: dict[str, tuple[datetime, datetime]] = {}
        for check in rollup:
            if not isinstance(check, dict):
                continue
            is_status_context = check.get("__typename") == "StatusContext" or (
                "context" in check and "name" not in check
            )
            name = str(
                (check.get("context") if is_status_context else check.get("name"))
                or check.get("name")
                or check.get("context")
                or "unnamed check"
            )
            if is_status_context:
                conclusion_value = check.get("state")
                timestamp_value = check.get("createdAt")
                order = (_parse_instant(timestamp_value), _EARLIEST_INSTANT)
            else:
                conclusion_value = check.get("conclusion")
                timestamp_value = check.get("completedAt")
                order = (
                    _parse_instant(check.get("startedAt")),
                    _parse_instant(timestamp_value),
                )
            conclusion = None if conclusion_value is None else str(conclusion_value).upper()
            if conclusion in _PENDING_CHECK_STATES:
                conclusion = None
            status_timestamp = None if timestamp_value is None else str(timestamp_value)
            if name in newest and order <= newest_order[name]:
                continue
            newest[name] = (name, conclusion, status_timestamp)
            newest_order[name] = order
        return newest
