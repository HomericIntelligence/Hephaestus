"""Behavior tests for dependency declarations in issue bodies (#3624)."""

from __future__ import annotations

import pytest

from hephaestus.automation.dependency_parser import parse_issue_dependencies


def test_part_of_clause_on_same_line_is_not_a_dependency() -> None:
    """The production signature from the issue must not leak the epic."""
    body = "Blocked by: #3326 and ADR PR #3331. Part of #3325."
    assert parse_issue_dependencies(body) == [3326, 3331]


def test_plain_comma_list_still_collected() -> None:
    """A comma list of dependencies is collected as before."""
    assert parse_issue_dependencies("Depends on #10, #20") == [10, 20]


def test_newline_terminates_keyword_scope() -> None:
    """A newline terminates the keyword scope."""
    body = "Blocked by #1\nPart of #99"
    assert parse_issue_dependencies(body) == [1]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Requires #7 (Part of #3), #8", [7, 8]),
        ("Blocked by #7 (parent: #8)", [7]),
        ("Blocked by #7, parent of epic #9", [7]),
        ("Depends on #1; Part of #9", [1]),
        ("Depends on #1; then #2", [1, 2]),
        ("dependencies: #42, #43", [42, 43]),
        ("No dependencies here", []),
    ],
    ids=[
        "paren-parent-ref",
        "paren-parent",
        "parent-clause-skip",
        "semicolon-part-of",
        "semicolon-plain",
        "yaml-style-keyword",
        "no-keywords",
    ],
)
def test_dependency_scenarios(body: str, expected: list[int]) -> None:
    """Dependency declarations survive; parent/epic prose never does."""
    assert parse_issue_dependencies(body) == expected


def test_dependencies_section_remains_honored() -> None:
    """The Dependencies heading section path is unchanged."""
    body = "Intro\n\n## Dependencies\n\n- #42\n- #43\n\n## Notes\n\n- #99\n"
    assert parse_issue_dependencies(body) == [42, 43]


def test_requires_version_with_periods_keeps_later_reference() -> None:
    """Periods inside numeric clauses do not end the keyword scope."""
    body = "Requires version 1.2.3 of the tool, see #55"
    assert parse_issue_dependencies(body) == [55]


def test_prose_negation_and_reverse_blocks_are_not_dependencies() -> None:
    """A dependency declaration does not harvest its own subject or later prose."""
    body = (
        "#703/#704 are not plan, implementation, relationship, or closure "
        "dependencies and must not be queried or edited for this work. "
        "The accepted requirements above are input to #714; then #715 implements it. "
        "#715 remains blocked by #475, #517, and #714, and then blocks #691 conformance."
    )
    assert parse_issue_dependencies(body) == [475, 517, 714]


def test_self_reference_in_adjacent_sentence_is_not_a_dependency() -> None:
    """A sentence that names the issue itself does not leak into the declaration."""
    body = "The acceptance criteria belong to #715. #715 remains blocked by #517."
    assert parse_issue_dependencies(body) == [517]


@pytest.mark.parametrize(
    ("body", "issue_number", "expected"),
    [
        ("This issue is not blocked by #715.", 1, []),
        ("No dependencies on #715.", 1, []),
        ("without dependencies on #10", 1, []),
        ("Blocked by #475 and blocks #691 conformance.", 1, [475]),
        ("#715 remains blocked by #715.", 715, []),
        ("#715 remains blocked by #475, #517.", 715, [475, 517]),
        ("Depends on #10, not #20.", 1, [10]),
        ("Depends on #10; no dependencies on #20.", 1, [10]),
        ("This issue isn't blocked by #715.", 1, []),
        ("No direct, indirect, or transitive dependencies on #715.", 1, []),
        ("The change is not optional and depends on #10.", 1, [10]),
        ("No changes are needed; dependencies: #10", 1, [10]),
        ("Depends on #10; #20 is not a dependency.", 1, [10]),
        ("Depends on #10, but #20 doesn't matter.", 1, [10]),
        ("Neither blocked by #10 nor #20", 1, []),
        ("No blockers, depends on #10", 1, [10]),
        ("No blockers, blocked by #5", 1, [5]),
        ("No blockers, dependencies: #10", 1, [10]),
        ("No blockers, but dependencies: #10", 1, [10]),
        ("Depends on #10 and not #20", 1, [10]),
        ("Depends on #10 and is part of #20", 1, [10]),
    ],
)
def test_negative_reverse_and_self_dependency_text(
    body: str, issue_number: int, expected: list[int]
) -> None:
    """Negation, reverse blocks prose, and self references do not declare dependencies."""
    assert parse_issue_dependencies(body, issue_number=issue_number) == expected
