"""Bounded mono-review body rendering and the moved-anchor fallback."""

from __future__ import annotations

import subprocess

import pytest

from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.automation.pipeline_github_reviews import (
    MAX_BODY_FINDINGS,
    MAX_REVIEW_BODY_CHARS,
    ReviewBodyOverflowError,
    render_review_body,
)


def _finding(index: int, body: str | None = None) -> dict[str, object]:
    return {
        "path": f"file{index}.py",
        "line": index,
        "severity": "major",
        "body": body or f"finding {index}",
    }


def test_bounded_body_keeps_every_finding() -> None:
    """Every finding appears in the one review body."""
    findings = [_finding(index) for index in range(5)]

    body = render_review_body("summary", findings)

    assert body.startswith("summary")
    for index in range(5):
        assert f"finding {index}" in body


def test_oversized_finding_section_raises_overflow() -> None:
    """A body that cannot hold every finding is rejected."""
    findings = [_finding(index, "x" * 3_000) for index in range(MAX_BODY_FINDINGS)]

    with pytest.raises(ReviewBodyOverflowError):
        render_review_body("summary", findings)


def test_finding_count_above_the_bound_raises_overflow() -> None:
    """A review above the finding-count bound is rejected."""
    findings = [_finding(index) for index in range(MAX_BODY_FINDINGS + 1)]

    with pytest.raises(ReviewBodyOverflowError):
        render_review_body("summary", findings)


def test_summary_truncation_keeps_the_finding_section() -> None:
    """A long summary is truncated before a finding is lost."""
    findings = [_finding(index) for index in range(3)]

    body = render_review_body("s" * MAX_REVIEW_BODY_CHARS, findings)

    assert len(body) <= MAX_REVIEW_BODY_CHARS
    assert "finding 2" in body


class _Github:
    """Record review publications and fail the first one on demand."""

    def __init__(self, fail_first: str | None = None) -> None:
        self.calls: list[tuple[list[dict[str, object]], list[dict[str, object]], str]] = []
        self._fail_first = fail_first

    def post_review(
        self,
        pr_number: int,
        inline: list[dict[str, object]],
        body_only: list[dict[str, object]],
        summary: str = "",
    ) -> None:
        del pr_number
        self.calls.append((inline, body_only, summary))
        if self._fail_first is not None:
            error = subprocess.CalledProcessError(1, ["gh"], stderr=self._fail_first)
            self._fail_first = None
            raise error


def test_422_fallback_places_every_finding_in_the_body() -> None:
    """A moved anchor republishes every finding in one body."""
    github = _Github(fail_first="gh: Unprocessable Entity (HTTP 422)")
    inline = [{"path": "a.py", "line": 2, "body": "inline"}]
    body_only = [{"path": "b.py", "line": 9, "body": "body"}]

    final_inline, final_body = PipelineGitHubJobRunner._post_review_with_fallback(
        github, 7, inline, body_only, "summary"
    )

    assert final_inline == []
    assert final_body == [*inline, *body_only]
    assert github.calls[-1][0] == []
    assert github.calls[-1][1] == [*inline, *body_only]


def test_422_fallback_reports_all_findings_as_body_only() -> None:
    """The returned split gives the gate every demoted finding."""
    github = _Github(fail_first="Unprocessable")
    inline = [{"path": "a.py", "line": 2, "body": "inline"}]

    _, final_body = PipelineGitHubJobRunner._post_review_with_fallback(
        github, 7, inline, [], "summary"
    )

    assert final_body == inline


def test_non_422_failure_is_not_retried() -> None:
    """A failure that is not an unplaceable anchor is re-raised."""
    github = _Github(fail_first="gh: Server Error (HTTP 500)")

    with pytest.raises(subprocess.CalledProcessError):
        PipelineGitHubJobRunner._post_review_with_fallback(github, 7, [], [], "summary")

    assert len(github.calls) == 1
