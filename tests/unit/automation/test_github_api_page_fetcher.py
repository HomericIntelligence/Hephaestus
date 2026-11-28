"""Tests for the shared GraphQL review-thread page fetcher."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

from hephaestus.automation.github_api.reviews import _make_thread_page_fetcher


def test_page_fetcher_omits_after_when_none() -> None:
    """The first page has no cursor variable."""
    runner = Mock(return_value={"nodes": [], "pageInfo": {}})
    fetch = _make_thread_page_fetcher("SPEC", "owner", "repo", 42, run_graphql=runner)

    fetch(None)

    runner.assert_called_once_with("SPEC", {"owner": "owner", "name": "repo", "number": 42})


def test_page_fetcher_includes_after_when_set() -> None:
    """A later page carries the cursor supplied by the collector."""
    runner: Mock = Mock(return_value={"nodes": [], "pageInfo": {}})
    fetch = _make_thread_page_fetcher("SPEC", "owner", "repo", 42, run_graphql=runner)

    fetch("cursor-1")

    runner.assert_called_once_with(
        "SPEC",
        {"owner": "owner", "name": "repo", "number": 42, "after": "cursor-1"},
    )


def test_page_fetcher_uses_the_supplied_runner() -> None:
    """Each caller passes its own ``_api.run_graphql``, so its patch seam holds."""
    seen: list[Any] = []

    def runner(spec: Any, variables: Any) -> dict[str, Any]:
        seen.append((spec, variables))
        return {"nodes": [], "pageInfo": {}}

    fetch = _make_thread_page_fetcher("SPEC", "o", "r", 7, run_graphql=runner)
    assert fetch("cursor") == {"nodes": [], "pageInfo": {}}
    assert seen == [("SPEC", {"owner": "o", "name": "r", "number": 7, "after": "cursor"})]
