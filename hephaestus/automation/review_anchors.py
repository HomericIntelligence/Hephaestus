"""Place review comments on the diff GitHub shows.

A comment with a path and a line on the new side of the diff becomes an inline
comment. Every other comment stays in the review body, so no comment is lost.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def valid_review_positions(diff_text: str) -> dict[str, set[int]]:
    """Map each changed file to the new-side lines GitHub accepts for a comment.

    GitHub answers HTTP 422 for an inline comment on a line that is not in the
    diff. An added or unchanged line in a hunk is accepted.

    Args:
        diff_text: Unified diff, the output of ``gh pr diff``.

    Returns:
        ``{path: {line, ...}}`` for every changed file.

    """
    positions: dict[str, set[int]] = {}
    path: str | None = None
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
            if path is not None:
                positions.setdefault(path, set())
            continue
        if raw.startswith("--- "):
            continue
        header = _HUNK_HEADER_RE.match(raw)
        if header:
            new_line = int(header.group(2))
            continue
        if path is None or not raw:
            continue
        marker = raw[0]
        if marker in "+ ":
            positions[path].add(new_line)
            new_line += 1
    return positions


def demote_moved_findings(
    findings: Sequence[dict[str, object]], diff_text: str
) -> list[dict[str, object]]:
    """Return every finding the diff cannot anchor, with its body unchanged.

    Use this after a source move. A finding whose line no longer appears in the
    live diff is demoted to the review body. It is not dropped and it does not
    fail the review.

    Args:
        findings: Findings with a ``body`` and, when known, ``path`` and ``line``.
        diff_text: The live unified diff of the pull request.

    Returns:
        The findings that must stay in the review body.

    """
    positions = valid_review_positions(diff_text)
    return [finding for finding in findings if not _placeable(finding, positions)]


def _placeable(finding: dict[str, object], positions: dict[str, set[int]]) -> bool:
    """Return whether the diff can anchor one finding inline."""
    path = finding.get("path")
    line = finding.get("line")
    return isinstance(path, str) and isinstance(line, int) and line in positions.get(path, ())


def place_findings(
    findings: Sequence[dict[str, object]], diff_text: str
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Split findings into inline comments and findings the diff cannot place.

    Args:
        findings: Findings with a ``body`` and, when known, a ``path`` and a ``line``.
        diff_text: The unified diff of the pull request.

    Returns:
        The inline findings and the findings that stay in the review body.

    """
    positions = valid_review_positions(diff_text)
    inline = [finding for finding in findings if _placeable(finding, positions)]
    body_only = [finding for finding in findings if not _placeable(finding, positions)]
    return inline, body_only
