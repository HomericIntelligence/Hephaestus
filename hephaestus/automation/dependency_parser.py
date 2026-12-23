"""Parse dependency declarations without GitHub or other external access."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

MAX_DEPENDENCY_FACTS = 100


@dataclass(frozen=True)
class DependencyFact:
    """Immutable lifecycle facts for one repository dependency node."""

    number: int
    typename: Literal["Issue", "PullRequest"]
    state: Literal["OPEN", "CLOSED", "MERGED"]
    merged: bool | None = None

    def __post_init__(self) -> None:
        """Reject a fact whose identity or lifecycle is contradictory."""
        if type(self.number) is not int or self.number <= 0:
            raise ValueError("dependency number must be a positive integer")
        if type(self.typename) is not str or self.typename not in {"Issue", "PullRequest"}:
            raise ValueError("dependency typename is invalid")
        if self.typename == "Issue":
            if self.state not in {"OPEN", "CLOSED"}:
                raise ValueError("issue dependency state is invalid")
            if self.merged is not None:
                raise ValueError("issue dependency cannot have merged state")
        else:
            if self.state not in {"OPEN", "CLOSED", "MERGED"}:
                raise ValueError("pull-request dependency state is invalid")
            if type(self.merged) is not bool:
                raise ValueError("pull-request dependency merged state is invalid")
            if self.merged != (self.state == "MERGED"):
                raise ValueError("pull-request state and merged field are inconsistent")

    @property
    def satisfied(self) -> bool:
        """Return whether this node proves a completed dependency."""
        if self.typename == "Issue":
            return self.state == "CLOSED"
        return self.merged is True


def canonical_dependency_numbers(dependencies: Sequence[int]) -> tuple[int, ...]:
    """Validate and return positive dependency numbers in canonical order."""
    numbers = tuple(dependencies)
    if len(numbers) > MAX_DEPENDENCY_FACTS:
        raise ValueError("dependency batch exceeds the bounded maximum")
    if any(type(number) is not int or number <= 0 for number in numbers):
        raise ValueError("dependency numbers must be positive integers")
    if len(set(numbers)) != len(numbers):
        raise ValueError("dependency numbers must be unique")
    if numbers != tuple(sorted(numbers)):
        raise ValueError("dependency numbers must be in canonical order")
    return numbers


def parse_issue_dependencies(  # noqa: C901
    issue_body: str, *, issue_number: int | None = None
) -> list[int]:
    """Return the unique issue numbers named as dependencies in *issue_body*.

    The parser reads references after explicit dependency keywords and list
    entries in a ``Dependencies`` section. It does not read GitHub or make any
    other external call.
    """
    dependencies: list[int] = []

    # Read only references that follow an explicit dependency keyword. Find
    # every keyword occurrence in a sentence so prose that names a
    # non-dependency before the real declaration does not make the
    # declaration's subject a dependency. A scope stops before reverse
    # direction verbs; clauses that describe parent/epic prose or negation
    # are skipped.
    dep_keywords = r"\b(?:depends on|blocked by|requires|dependencies?:?)\b"
    keyword_re = re.compile(dep_keywords, re.IGNORECASE)
    clause_split_re = re.compile(
        r"(?<=[.!?])\s+|;|,|\(|\)|\[|\]|\band\b|\bbut\b",
        re.IGNORECASE,
    )
    prose_re = re.compile(
        r"\b(?:part of|child of|sub-?issue of|parent(?: of)?|epic(?: of)?|relates? to)\b",
        re.IGNORECASE,
    )
    negation_re = re.compile(
        r"(?:\b(?:not|never|without|no(?:\s+longer)?|cannot|neither|nor|nothing)\b|n't\b)",
        re.IGNORECASE,
    )
    strong_clause_split_re = re.compile(r";|\band\b|\bbut\b", re.IGNORECASE)
    reverse_scope_re = re.compile(r"\b(?:blocks|implements|preserves?)\b", re.IGNORECASE)
    sentence_split_re = re.compile(r"(?<=[.!?])\s+")
    for line in issue_body.split("\n"):
        for sentence in sentence_split_re.split(line):
            for keyword_match in keyword_re.finditer(sentence):
                prefix = sentence[: keyword_match.start()]
                # A comma whose following text is empty ends the previous clause,
                # so "No blockers, dependencies: #10" keeps its dependency. A
                # non-empty comma run stays one phrase, so "No direct, indirect,
                # or transitive dependencies on #715" remains negated.
                if not prefix.rsplit(",", 1)[-1].strip():
                    local_prefix = ""
                else:
                    local_prefix = strong_clause_split_re.split(prefix)[-1]
                if negation_re.search(local_prefix):
                    continue
                scope = sentence[keyword_match.end() :]
                reverse = reverse_scope_re.search(scope)
                if reverse is not None:
                    scope = scope[: reverse.start()]
                for clause in clause_split_re.split(scope):
                    if prose_re.search(clause) or negation_re.search(clause):
                        continue
                    for match in re.finditer(r"#(\d+)", clause):
                        dependencies.append(int(match.group(1)))

    # Also read issue references in list items under a Dependencies heading.
    dep_section_match = re.search(
        r"##\s*Dependencies.*?\n(.*?)(?=##|\Z)", issue_body, re.IGNORECASE | re.DOTALL
    )
    if dep_section_match:
        list_pattern = r"^\s*[-*]\s*#(\d+)"
        for match in re.finditer(list_pattern, dep_section_match.group(1), re.MULTILINE):
            dependencies.append(int(match.group(1)))

    if issue_number is not None:
        dependencies = [dependency for dependency in dependencies if dependency != issue_number]
    return list(dict.fromkeys(dependencies))


__all__ = [
    "MAX_DEPENDENCY_FACTS",
    "DependencyFact",
    "canonical_dependency_numbers",
    "parse_issue_dependencies",
]
