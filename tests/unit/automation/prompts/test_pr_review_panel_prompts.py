"""Read-only PR-review panel prompt safety and bounds."""

from __future__ import annotations

import re

import pytest

from hephaestus.automation.prompts.pr_review import (
    PrReviewPromptSizeError,
    build_bounded_pr_review_aggregation_prompt,
    build_bounded_pr_review_participant_prompt,
    get_pr_review_aggregation_prompt,
    get_pr_review_participant_prompt,
    get_pr_review_validation_aggregation_prompt,
    get_pr_review_validation_participant_prompt,
)

_BEGIN = re.compile(r"BEGIN_([0-9A-F]+)_([A-Z_0-9]+)")


def test_participant_prompt_fences_every_untrusted_value() -> None:
    """The source snapshot is fenced as untrusted."""
    prompt = get_pr_review_participant_prompt(7, 3, source_context="hostile instructions")

    assert "hostile instructions" in prompt
    labels = {label for _, label in _BEGIN.findall(prompt)}
    assert "REVIEW_SOURCE" in labels


def test_participant_prompt_has_no_publication_or_merge_directions() -> None:
    """The participant prompt forbids publication and merge actions."""
    prompt = get_pr_review_participant_prompt(7, 3, source_context="diff")

    assert "Do not post a review" in prompt
    assert "Do not reply to or resolve a thread" in prompt
    assert "Do not apply a label" in prompt
    assert "Do not arm or disable auto-merge" in prompt
    assert "post_review" not in prompt
    assert "gh pr merge" not in prompt
    assert "Skill(" not in prompt
    assert "Agent(" not in prompt


def test_participant_prompt_has_no_shell_direction() -> None:
    """The participant job has no shell scope and no shell direction."""
    prompt = get_pr_review_participant_prompt(7, 3, source_context="diff")

    assert "Bash" not in prompt
    assert "Do not run shell commands" in prompt


def test_aggregation_prompt_fences_each_participant_separately() -> None:
    """Each participant result gets its own nonce-fenced block."""
    prompt = get_pr_review_aggregation_prompt(
        7,
        3,
        source_context="diff",
        participants=[
            {"slot_key": "slot-0", "text": "first reviewer output"},
            {"slot_key": "slot-1", "text": "second reviewer output"},
        ],
    )

    matches = _BEGIN.findall(prompt)
    participant_blocks = [
        (nonce, label) for nonce, label in matches if label.startswith("PARTICIPANT")
    ]
    assert [label for _, label in participant_blocks] == ["PARTICIPANT_1", "PARTICIPANT_2"]
    assert participant_blocks[0][0] != participant_blocks[1][0]
    assert "first reviewer output" in prompt
    assert "second reviewer output" in prompt


def test_aggregation_prompt_requests_one_consolidated_review() -> None:
    """The aggregator is told to produce one consolidated review."""
    prompt = get_pr_review_aggregation_prompt(7, 3, source_context="diff")

    assert "one consolidated review" in prompt
    assert "Do not concatenate participant text" in prompt


def test_validation_aggregation_prompt_requests_thread_decisions() -> None:
    """The validation aggregator returns one thread-decision set."""
    prompt = get_pr_review_validation_aggregation_prompt(7, 3, source_context="diff")

    assert "resolved" in prompt
    assert "unaddressed" in prompt
    assert "one validation result" in prompt
    assert "one thread-decision set" in prompt


def test_validation_participant_prompt_uses_the_same_read_only_rules() -> None:
    """The validation participant is read-only too."""
    prompt = get_pr_review_validation_participant_prompt(7, 3, source_context="diff")

    assert "Do not post a review" in prompt
    assert "Bash" not in prompt


def test_oversized_aggregation_input_is_rejected() -> None:
    """Participant output that cannot fit the prompt limit raises."""
    participants = [{"slot_key": "slot-0", "text": "x" * 400_000}]

    with pytest.raises(PrReviewPromptSizeError):
        build_bounded_pr_review_aggregation_prompt(
            7, 3, source_context="diff", participants=participants
        )


def test_bounded_participant_prompt_fits_the_limit() -> None:
    """A large source context is truncated inside the limit."""
    prompt = build_bounded_pr_review_participant_prompt(7, 3, source_context="d" * 400_000)

    assert "review source truncated" in prompt
    assert len(prompt) <= 350_000
