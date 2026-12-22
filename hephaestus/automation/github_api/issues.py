"""GitHub issue helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import hephaestus.automation.github_api as _api
from hephaestus.git.gh.rate_limit import OperationDeadlineExpired
from hephaestus.utils.helpers import strip_null_bytes

from ..comment_identity import (
    has_marker_alias,
    is_current_planning_marker,
    is_planning_marker,
    select_unambiguous_comment,
    validate_planning_body_for_write,
    validate_planning_comment_identities,
)
from ..dependency_parser import parse_issue_dependencies as parse_issue_dependencies
from ..models import IssueInfo, IssueState
from ..protocol import comment_marker_aliases
from ..review_journal import (
    has_exact_leading_marker,
)

logger = logging.getLogger(__name__)

MAX_ISSUE_JOURNAL_COMMENTS = 2_000
MAX_ISSUE_JOURNAL_BODY_BYTES = 16 * 1024 * 1024
_ISSUE_COMMENT_PAGE_SIZE = 100


def issue_body_digest(body: str) -> str:
    """Return the SHA-256 token for the exact UTF-8 issue body text."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def _body_file(body: str) -> Iterator[str]:
    """Yield a path to a temporary file containing *body*, deleted on exit.

    Use with ``gh <subcmd> --body-file <path>`` instead of ``--body <body>`` so
    large bodies (e.g. multi-KB implementation plans) don't bloat error logs or
    risk hitting argv-size limits. The AGENTS.md convention says temporary
    files belong under ``build/`` of the current repo; if that directory
    exists we use it, otherwise we fall back to the system tempdir.
    """
    build_dir = Path.cwd() / "build"
    tmp_dir = str(build_dir) if build_dir.is_dir() else None
    fd, path = tempfile.mkstemp(
        prefix="gh-body-",
        suffix=".md",
        dir=tmp_dir,
    )
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def issue_read_failure_category(error: BaseException) -> str:
    """Return a fixed failure category without subprocess data."""
    if isinstance(error, subprocess.TimeoutExpired):
        return "subprocess-timeout"
    if isinstance(error, subprocess.CalledProcessError):
        stderr = error.stderr
        if isinstance(stderr, bytes):
            stderr = stderr[:8192].decode("utf-8", errors="replace")
        text = stderr[:8192].lower() if isinstance(stderr, str) else ""
        if "tls handshake timeout" in text:
            return "tls-timeout"
        if "tcp" in text and ("timeout" in text or "timed out" in text):
            return "tcp-timeout"
        return "subprocess-failed"
    if isinstance(error, subprocess.SubprocessError):
        return "subprocess-failed"
    if isinstance(error, OSError):
        return "os-error"
    if isinstance(error, (ValueError, TypeError)):
        return "invalid-response"
    return "read-failed"


def _issue_read_failure_cause(error: BaseException) -> str:
    """Return structured cause metadata without command, path, or response content."""
    if isinstance(error, subprocess.CalledProcessError):
        return f"gh exited with status {error.returncode}"
    if isinstance(error, OperationDeadlineExpired):
        return str(error)
    if isinstance(error, subprocess.TimeoutExpired):
        return f"subprocess timed out after {error.timeout} seconds"
    if isinstance(error, json.JSONDecodeError):
        return f"response JSON was invalid at line {error.lineno}, column {error.colno}"
    if isinstance(error, OSError):
        return f"{type(error).__name__} (errno={error.errno})"
    return type(error).__name__


def issue_read_error(issue_number: int, error: BaseException) -> RuntimeError:
    """Build an issue-read error with a category and safe structured cause."""
    return RuntimeError(
        f"Failed to fetch issue #{issue_number}: {issue_read_failure_category(error)}; "
        f"{_issue_read_failure_cause(error)}"
    )


def gh_issue_json(
    issue_number: int,
    repo: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch issue data as JSON.

    Args:
        issue_number: GitHub issue number
        repo: Repository owner and name. If you do not supply repo, use the current checkout.

    Returns:
        Issue data dictionary

    Raises:
        RuntimeError: If issue fetch fails

    """
    try:
        result = _api._gh_call(
            [
                "issue",
                "view",
                str(issue_number),
                "--json",
                "number,title,state,labels,body",
                *_repo_args(repo),
            ],
        )
        parsed = json.loads(result.stdout)
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Failed to fetch issue #{issue_number}: non-object response")
        data = cast(dict[str, Any], parsed)
        raw_body = data.get("body")
        authority_sanitized = False
        # Strip stray NUL bytes at the source so downstream prompt assembly never
        # feeds an embedded null into a subprocess argv (#1661). Title/body are the
        # free-text fields consumed by the planner/implementer prompts; warn on a
        # strip so the (rare) mutation of a user-visible field is never silent.
        # Keep the digest bound to the raw GitHub body and mark any sanitized
        # projection so planning can fail closed instead of treating it as exact
        # recovery or finalized-plan authority.
        for field in ("title", "body"):
            value = data.get(field)
            if isinstance(value, str):
                cleaned = strip_null_bytes(value)
                if cleaned != value:
                    authority_sanitized = True
                    _api.logger.warning(
                        "Stripped NUL byte(s) from issue #%s %s field", issue_number, field
                    )
                    data[field] = cleaned
        if authority_sanitized:
            data["authoritySanitized"] = True
        if isinstance(raw_body, str):
            data["bodyDigest"] = issue_body_digest(raw_body)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError, TypeError, ValueError) as e:
        raise issue_read_error(issue_number, e) from e
    return data


def _repo_args(repo: tuple[str, str] | None) -> list[str]:
    """Return the explicit ``--repo owner/name`` selector args when given."""
    if repo is None:
        return []
    owner, name = repo
    return ["--repo", f"{owner}/{name}"]


def gh_issue_comment(issue_number: int, body: str, repo: tuple[str, str] | None = None) -> None:
    """Post a comment to an issue.

    Args:
        issue_number: GitHub issue number
        body: Comment body text
        repo: ``(owner, name)`` owning *issue_number*; ambient cwd when omitted
            (correct only for single-repo callers, #2245/#2256)

    Raises:
        RuntimeError: If comment post fails

    """
    try:
        with _body_file(body) as path:
            _api._gh_call(
                ["issue", "comment", str(issue_number), "--body-file", path, *_repo_args(repo)]
            )
        _api.logger.info("Posted comment to issue #%s", issue_number)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to post comment to issue #{issue_number}: {e}") from e


def _fetch_issue_comment_ids(
    issue_number: int, repo: tuple[str, str] | None = None
) -> list[dict[str, Any]]:
    """Return recent issue comments with ids, ownership, and author metadata.

    Unlike :func:`_fetch_issue_comments_graphql` in ``review_state`` (which
    fetches ``body``/``url`` for verdict parsing), this also requests
    ``databaseId`` — the integer id required by the REST update/delete
    endpoints (``/repos/{o}/{r}/issues/comments/{id}``). Newest-first from
    GraphQL is reversed to chronological order so "last match wins" matches
    the rest of the pipeline.

    Args:
        issue_number: GitHub issue number, meaningful only within *repo*.
        repo: ``(owner, name)`` of the repository owning *issue_number*. When
            omitted the repo is resolved from the ambient working directory,
            which is correct only for single-repo callers. The multi-repo loop
            MUST pass this explicitly: an issue number carries no repo, so
            ambient resolution sent cross-repo lookups to the CWD repo,
            404-ing (or, on number collision, silently reading an unrelated
            issue) and tripping the ``github-api`` circuit breaker (#1795).

    Raises a typed GraphQL error when the comment index cannot be proven.

    """
    owner, name = repo if repo is not None else _api.get_repo_info()
    comments = _api.run_graphql(
        _api.issue_comment_ids_query(owner, name, issue_number),
        {"owner": owner, "name": name, "number": issue_number},
    )
    return list(reversed(comments))


def fetch_issue_comments_metadata(
    issue_number: int,
    repo: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return every issue comment in creation order with ownership metadata.

    This strict journal read uses the paginated REST issue-comment channel.
    Unlike the legacy best-effort GraphQL helper above, errors propagate and
    the result is not capped at 100 comments. Durable journal reconciliation
    must distinguish "there are no comments" from "GitHub could not be read".
    """
    owner, name = repo if repo is not None else _api.get_repo_info()
    return _fetch_issue_comments_paginated(
        issue_number,
        owner=owner,
        name=name,
        call=_api._gh_call,
    )


def _fetch_issue_comments_paginated(
    issue_number: int,
    *,
    owner: str,
    name: str,
    call: Callable[[list[str]], Any],
) -> list[dict[str, Any]]:
    """Fetch a complete chronological journal within an explicit ingest cap."""
    comments: list[dict[str, Any]] = []
    body_bytes = 0
    page_number = 1
    while True:
        endpoint = (
            f"/repos/{owner}/{name}/issues/{int(issue_number)}/comments"
            f"?per_page={_ISSUE_COMMENT_PAGE_SIZE}&page={page_number}"
        )
        try:
            result = call(["api", endpoint])
            page = json.loads(result.stdout or "[]")
        except Exception as exc:
            raise RuntimeError(
                f"Failed to fetch complete comment journal for #{issue_number}: {exc}"
            ) from exc
        if not isinstance(page, list):
            raise RuntimeError(
                f"Failed to fetch complete comment journal for #{issue_number}: "
                "GitHub returned a non-list comment page"
            )
        if len(comments) + len(page) > MAX_ISSUE_JOURNAL_COMMENTS:
            raise RuntimeError(
                f"Issue #{issue_number} comment journal exceeds "
                f"{MAX_ISSUE_JOURNAL_COMMENTS} entries; manual recovery is required"
            )
        for index, comment in enumerate(page):
            if not isinstance(comment, dict):
                raise RuntimeError(
                    f"Failed to fetch complete comment journal for #{issue_number}: "
                    f"comment {index} was not an object"
                )
            normalized = dict(comment)
            if normalized.get("databaseId") is None and normalized.get("id") is not None:
                normalized["databaseId"] = normalized["id"]
            body_bytes += len(str(normalized.get("body", "")).encode("utf-8"))
            if body_bytes > MAX_ISSUE_JOURNAL_BODY_BYTES:
                raise RuntimeError(
                    f"Issue #{issue_number} comment journal exceeds "
                    f"{MAX_ISSUE_JOURNAL_BODY_BYTES} body bytes; manual recovery is required"
                )
            comments.append(normalized)
        if len(page) < _ISSUE_COMMENT_PAGE_SIZE:
            return comments
        page_number += 1


def gh_issue_delete_comment(
    comment_id: int,
    repo: tuple[str, str] | None = None,
    *,
    missing_ok: bool = False,
) -> None:
    """Delete a single issue comment by its REST database id.

    Args:
        comment_id: The integer ``databaseId`` of the issue comment.
        repo: Repository owning the comment; ambient repository when omitted.
        missing_ok: Treat a confirmed GitHub HTTP 404 as success. Canonical
            comment convergence uses this when concurrent writers may both
            select the same obsolete duplicate for deletion.

    Raises:
        RuntimeError: If the delete call fails.

    """
    owner, name = repo if repo is not None else _api.get_repo_info()
    try:
        _api._gh_call(
            [
                "api",
                "--method",
                "DELETE",
                f"/repos/{owner}/{name}/issues/comments/{comment_id}",
            ],
        )
        _api.logger.info("Deleted issue comment %s", comment_id)
    except subprocess.CalledProcessError as e:
        error_text = " ".join(
            value.decode(errors="replace") if isinstance(value, bytes) else str(value or "")
            for value in (e.stderr, e.stdout)
        )
        if missing_ok and "404" in error_text and "not found" in error_text.lower():
            _api.logger.info("Issue comment %s was already deleted", comment_id)
            return
        raise RuntimeError(f"Failed to delete issue comment {comment_id}: {e}") from e


def gh_issue_upsert_comment(
    issue_number: int,
    marker_prefix: str,
    body: str,
    repo: tuple[str, str] | None = None,
) -> int | None:
    """Create-or-update the single issue comment keyed by ``marker_prefix``.

    The marker must be an opaque canonical marker at byte zero of the outgoing
    body. Versioned recovery bodies use the recovery marker family and the
    full-journal selector. Display headings and old heading-only
    comments do not have an effect.

    For a shared plan or review marker, this function delegates to the
    authenticated-actor upsert path. That path rejects foreign, unverifiable,
    repeated, and cross-role planning identities before it creates or updates
    a comment. Other marker families use the behavior that follows.

    Behavior for a different marker family:
    - Find each comment whose body has the exact top-level marker.
    - If there is no matching comment, create a comment.
    - If there is one matching comment, update it with ``body``. Then, verify
      the exact replacement.
    - If there is more than one matching comment, stop for manual recovery.
      If the function selects the last comment, it can remove a different
      artifact.

    Args:
        issue_number: GitHub issue number.
        marker_prefix: The role marker the comment body must start with.
        body: The full new comment body that starts with the marker.

    Returns:
        The ``databaseId`` of an updated comment. A new comment for a different
        marker family returns ``None``. A shared plan, review, or recovery
        comment returns its verified actor-owned ``databaseId`` after creation
        or update.

    Raises:
        RuntimeError: A comment mutation error occurs.

    """
    if not has_exact_leading_marker(body, marker_prefix):
        raise ValueError(f"canonical comment body must start with marker {marker_prefix!r}")
    if is_planning_marker(marker_prefix) and not is_current_planning_marker(marker_prefix):
        raise ValueError("new planning comments must use a shared HomericIntelligence marker")
    validate_planning_body_for_write(marker_prefix, body)
    if is_planning_marker(marker_prefix):
        return gh_issue_upsert_owned_comment(
            issue_number,
            marker_prefix,
            body,
            repo=repo,
        )
    comments = _api._fetch_issue_comment_ids(issue_number, repo)
    matching = [
        comment
        for comment in comments
        if has_marker_alias(str(comment.get("body", "")), (marker_prefix,))
        and comment.get("databaseId") is not None
    ]

    target = select_unambiguous_comment(
        matching,
        marker=marker_prefix,
        aliases=(marker_prefix,),
        body_of=lambda comment: str(comment.get("body", "")),
        ownership="canonical",
    )
    if target is None:
        # No existing comment with this marker — create a fresh one.
        _api.gh_issue_comment(issue_number, body, repo=repo)
        return None

    target_id = int(target["databaseId"])
    owner, name = repo if repo is not None else _api.get_repo_info()
    if str(target.get("body", "")) != body:
        try:
            with _body_file(body) as path:
                _api._gh_call(
                    [
                        "api",
                        "--method",
                        "PATCH",
                        f"/repos/{owner}/{name}/issues/comments/{target_id}",
                        "-F",
                        f"body=@{path}",
                    ],
                )
            _api.logger.info("Updated issue comment %s (marker %r)", target_id, marker_prefix)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"Failed to update issue comment {target_id} on #{issue_number}: {e}"
            ) from e

        confirmed = select_unambiguous_comment(
            [
                comment
                for comment in _api._fetch_issue_comment_ids(issue_number, repo)
                if has_marker_alias(str(comment.get("body", "")), (marker_prefix,))
                and comment.get("databaseId") is not None
            ],
            marker=marker_prefix,
            aliases=(marker_prefix,),
            body_of=lambda comment: str(comment.get("body", "")),
            ownership="canonical",
        )
        if (
            confirmed is None
            or int(confirmed["databaseId"]) != target_id
            or str(confirmed.get("body", "")) != body
        ):
            raise RuntimeError(
                f"updated canonical comment {target_id} on #{issue_number} was not confirmed"
            )
    return target_id


def _validate_shared_planning_identities(
    marker_prefix: str,
    comments: list[dict[str, Any]],
    *,
    owned_of: Callable[[dict[str, Any]], bool],
) -> None:
    """Reject unsafe shared planning identities before a role mutation."""
    if is_planning_marker(marker_prefix):
        validate_planning_comment_identities(
            comments,
            body_of=lambda comment: str(comment.get("body", "")),
            owned_of=owned_of,
        )


def _comment_is_owned(viewer_login: str, comment: dict[str, Any]) -> bool:
    """Return whether the authenticated actor wrote ``comment``."""
    if "viewerDidAuthor" in comment:
        return bool(comment.get("viewerDidAuthor"))
    user = comment.get("user") or comment.get("author")
    login = user.get("login") if isinstance(user, dict) else ""
    return bool(login) and str(login).lower() == viewer_login


def _marker_comments(
    comments: list[dict[str, Any]],
    marker_aliases: tuple[str, ...],
    viewer_login: str | None = None,
) -> list[dict[str, Any]]:
    """Return marker-bearing comments, newest last, optionally actor-filtered.

    Set ``viewer_login`` when the caller patches a comment in place. That
    caller never rewrites a comment another author wrote, so selection reads
    ownership there.
    """
    return [
        comment
        for comment in comments
        if has_marker_alias(str(comment.get("body", "")), marker_aliases)
        and comment.get("databaseId") is not None
        and (viewer_login is None or _comment_is_owned(viewer_login, comment))
    ]


def _present_markers(
    comments: list[dict[str, Any]], marker_aliases: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Return marker-bearing comments, whatever author and whatever id.

    This answers "does a pointer exist". It does not read ``databaseId``,
    because a comment without one would otherwise look absent and the caller
    would post a duplicate.
    """
    return [
        comment
        for comment in comments
        if has_marker_alias(str(comment.get("body", "")), marker_aliases)
    ]


def _select_pointer(
    issue_number: int,
    marker_prefix: str,
    marker_aliases: tuple[str, ...],
    viewer_login: str,
    repo: tuple[str, str] | None,
    comments: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Return this actor's newest pointer from a fresh read of the issue."""
    if comments is None:
        comments = _api.fetch_issue_comments_metadata(issue_number, repo)
        _validate_shared_planning_identities(
            marker_prefix,
            comments,
            owned_of=lambda comment: _comment_is_owned(viewer_login, comment),
        )
    return select_unambiguous_comment(
        _marker_comments(comments, marker_aliases, viewer_login),
        marker=marker_prefix,
        aliases=marker_aliases,
        body_of=lambda comment: str(comment.get("body", "")),
    )


def _only_foreign_pointer_exists(
    foreign: list[dict[str, Any]], marker_prefix: str, issue_number: int
) -> bool:
    """Report when another author holds the only planning pointer.

    The helper never patches or deletes a comment that another author wrote,
    and it does not add a second comment for the same role. The caller stops
    without a write when this returns True.
    """
    if not foreign:
        return False
    logger.warning(
        "comment_identity: a planning comment for %r exists on #%s, but this actor "
        "does not own it; leaving it in place and writing no duplicate",
        marker_prefix,
        issue_number,
    )
    return True


def gh_issue_upsert_owned_comment(
    issue_number: int,
    marker_prefix: str,
    body: str,
    repo: tuple[str, str] | None = None,
) -> int | None:
    """Upsert only the authenticated actor's canonical comment.

    The helper patches only a comment that the authenticated actor wrote. When
    another author holds the only planning pointer, it logs a warning, leaves
    that comment in place, and writes no duplicate. Other marker families keep
    their existing ownership behavior. This helper is the standalone
    automation equivalent of ``PipelineGitHub.upsert_issue_comment``.
    """
    if is_planning_marker(marker_prefix) and not is_current_planning_marker(marker_prefix):
        raise ValueError("new planning comments must use a shared HomericIntelligence marker")
    if not has_exact_leading_marker(body, marker_prefix):
        raise ValueError(f"canonical comment body must start with marker {marker_prefix!r}")
    validate_planning_body_for_write(marker_prefix, body)
    viewer_login = (_api.gh_current_login() or "").lower()
    if not viewer_login:
        raise RuntimeError("cannot verify GitHub comment ownership: viewer login unavailable")

    marker_aliases = comment_marker_aliases(marker_prefix)

    comments = _api.fetch_issue_comments_metadata(issue_number, repo)
    _validate_shared_planning_identities(
        marker_prefix,
        comments,
        owned_of=lambda comment: _comment_is_owned(viewer_login, comment),
    )
    target = _select_pointer(
        issue_number, marker_prefix, marker_aliases, viewer_login, repo, comments
    )
    if target is None:
        if _only_foreign_pointer_exists(
            _present_markers(comments, marker_aliases), marker_prefix, issue_number
        ):
            return None
        _api.gh_issue_comment(issue_number, body, repo=repo)
        # Re-read after create. This closes the concurrent-create window and
        # proves that the authenticated actor owns the canonical pointer.
        target = _select_pointer(issue_number, marker_prefix, marker_aliases, viewer_login, repo)
        if target is None:
            raise RuntimeError(
                f"created canonical comment on #{issue_number} was not readable after create"
            )

    target_id = int(target["databaseId"])
    owner, name = repo if repo is not None else _api.get_repo_info()
    if str(target.get("body", "")) != body:
        try:
            with _body_file(body) as path:
                _api._gh_call(
                    [
                        "api",
                        "--method",
                        "PATCH",
                        f"/repos/{owner}/{name}/issues/comments/{target_id}",
                        "-F",
                        f"body=@{path}",
                    ]
                )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"Failed to update issue comment {target_id} on #{issue_number}: {error}"
            ) from error
        target = _select_pointer(issue_number, marker_prefix, marker_aliases, viewer_login, repo)
        if (
            target is None
            or int(target["databaseId"]) != target_id
            or str(target.get("body", "")) != body
        ):
            raise RuntimeError(f"updated canonical comment on #{issue_number} was not confirmed")
    return target_id


def _parse_issue_number(output: str) -> int:
    """Extract issue number from gh issue create output (URL or bare number)."""
    match = re.search(r"/issues/(\d+)", output)
    if match:
        return int(match.group(1))
    return int(output.split("/")[-1])


def gh_issue_create(title: str, body: str, labels: list[str] | None = None) -> int:
    """Create a new GitHub issue, auto-creating any missing labels.

    Args:
        title: Issue title
        body: Issue body/description
        labels: Optional list of label names to apply. Missing labels are
            created automatically before the issue is filed.

    Returns:
        Created issue number

    Raises:
        RuntimeError: If issue creation fails

    """
    try:
        if labels:
            _api._ensure_labels_exist(labels)

        with _body_file(body) as body_path:
            # Title is a direct argv element; a stray NUL would make gh's
            # subprocess invocation raise ``ValueError: embedded null byte`` (#1661).
            cmd = ["issue", "create", "--title", strip_null_bytes(title), "--body-file", body_path]
            if labels:
                for label in labels:
                    cmd.extend(["--label", label])

            try:
                result = _api._gh_call(cmd)
            except subprocess.CalledProcessError as e:
                # On a label-not-found error (race or cache miss), create the label and retry once.
                stderr = e.stderr if e.stderr else ""
                m = re.search(
                    r"could not add label:\s*'([^']+)'\s*not found", stderr, re.IGNORECASE
                )
                if m and labels:
                    missing_label = m.group(1)
                    _api.logger.warning(
                        "Label '%s' not found after pre-create; recreating and retrying",
                        missing_label,
                    )
                    _api.gh_create_label(missing_label)
                    result = _api._gh_call(cmd)
                else:
                    raise

        output = result.stdout.strip()
        try:
            issue_number = _parse_issue_number(output)
        except (ValueError, IndexError) as e:
            raise RuntimeError(f"Failed to parse issue number from output: {output}") from e

        _api.logger.info("Created issue #%s", issue_number)
        return issue_number

    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to create issue: {e}") from e


def gh_list_open_issues(limit: int = 500, *, timeout: int = 120) -> list[int]:
    """Return issue numbers for all open issues in the current repository, ascending.

    Args:
        limit: Maximum number of issues to fetch (default 500).

    Returns:
        Sorted list of open issue numbers.

    Raises:
        RuntimeError: If fetching issues fails.

    """
    try:
        result = _api._gh_call(
            [
                "issue",
                "list",
                "--state",
                "open",
                "--limit",
                str(limit),
                "--json",
                "number",
            ],
            timeout=timeout,
        )
        data = json.loads(result.stdout)
        return sorted(item["number"] for item in data)
    except (subprocess.CalledProcessError, json.JSONDecodeError, KeyError) as e:
        raise RuntimeError(f"Failed to list open issues: {e}") from e


_CLOSES_LINE_RE = re.compile(r"^Closes #\d+\s*$", re.MULTILINE)


def _assert_body_has_closes(body: str) -> None:
    """Raise if *body* does not contain a 'Closes #N' line.

    Hard-fail rather than auto-fix: a missing closes line means the caller did
    not link a tracking issue, and silently appending one would just hide the
    bug. See repo PR policy.
    """
    if not _CLOSES_LINE_RE.search(body):
        raise ValueError(
            "PR body must contain a 'Closes #N' line per repo policy "
            "(must match ^Closes #\\d+$ on its own line, case-sensitive)"
        )


def is_issue_closed(
    issue_number: int,
    cached_states: dict[int, IssueState] | None = None,
    *,
    repo: tuple[str, str] | None = None,
) -> bool:
    """Check if an issue is closed.

    Args:
        issue_number: GitHub issue number
        cached_states: Optional pre-fetched states cache
        repo: Repository owner and name. If you do not supply repo, use the current checkout.

    Returns:
        True if issue is closed

    """
    if cached_states and issue_number in cached_states:
        # A merged PR referenced as a dependency is terminal too, so treat
        # MERGED as "closed" for skip purposes.
        return cached_states[issue_number].is_done

    try:
        issue_data = _api.gh_issue_json(issue_number, repo=repo)
        return issue_data["state"] in ("CLOSED", "MERGED")
    except Exception as e:
        _api.logger.warning("Failed to check if issue #%s is closed: %s", issue_number, e)
        return False


def fetch_issue_info(issue_number: int) -> IssueInfo:
    """Fetch complete issue information.

    Args:
        issue_number: GitHub issue number

    Returns:
        IssueInfo instance

    Raises:
        RuntimeError: If fetch fails

    """
    issue_data = _api.gh_issue_json(issue_number)

    number = issue_data["number"]
    dependencies = [
        dependency
        for dependency in _api.parse_issue_dependencies(issue_data.get("body", ""))
        if dependency != number
    ]
    return IssueInfo(
        number=number,
        title=issue_data["title"],
        body=issue_data.get("body", ""),
        state=IssueState(issue_data["state"]),
        labels=[label["name"] for label in issue_data.get("labels", [])],
        dependencies=dependencies,
        authority_sanitized=issue_data.get("authoritySanitized") is True,
    )
