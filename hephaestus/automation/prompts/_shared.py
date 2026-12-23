"""Shared helpers and constants for prompt templates.

Provides path-relativization and iteration helpers used by the loop
prompts, and re-exports the untrusted-input fencing units from
``hephaestus.prompts.fencing`` (issue #3509) so existing prompt-builder
imports keep working.

Prompt builders share these primitives and the library prompt catalog.
"""

import logging
from pathlib import Path

from hephaestus.prompts import PromptCatalog
from hephaestus.prompts.fencing import (
    FencedContent as FencedContent,
    fence_content as fence_content,
    fence_untrusted as fence_untrusted,
    get_untrusted_notice as get_untrusted_notice,
)

# The canonical fencing primitives live in hephaestus.prompts.fencing (issue
# #3509). __all__ marks the re-exports so static checks accept them; current
# callers still import the names from this module.
__all__ = [
    "FencedContent",
    "bounded_prompt_field",
    "fence_content",
    "fence_untrusted",
    "get_terse_output_directive",
    "get_untrusted_notice",
    "is_prompt_size_failure",
]

_prompts_logger = logging.getLogger("hephaestus.automation.prompts")

# Package-internal alias preserved for existing callers/tests; the canonical
# primitive now lives in hephaestus.prompts.fencing.
_fence_untrusted = fence_untrusted


def is_prompt_size_failure(error: object) -> bool:
    """Return whether an agent failure reports a prompt or context size limit."""
    text = str(error or "").casefold()
    return any(
        marker in text
        for marker in (
            "input length",
            "maximum allowed",
            "context length",
            "context window",
            "maximum context",
            "too many tokens",
            "output-limit",
            "output_limit",
            "output limit",
            "output exceeds",
            "exceeds policy",
            "prompt is too long",
        )
    )


def bounded_prompt_field(value: object, *, limit: int) -> str:
    """Return a bounded prompt field with a visible middle omission marker."""
    if not isinstance(value, str):
        return ""
    if len(value) <= limit:
        return value
    omission = "\n...[truncated]...\n"
    keep = max(0, limit - len(omission))
    head = keep * 2 // 3
    tail = keep - head
    return f"{value[:head]}{omission}{value[-tail:] if tail else ''}"


def _relativize_path(path: str, repo_root: str | None) -> str:
    """Return *path* relative to *repo_root* when possible.

    If *repo_root* is ``None`` or *path* is not under *repo_root*, the
    original *path* is returned unchanged and a warning is logged so
    operators know an absolute path is being injected.

    Args:
        path: Filesystem path to relativize.
        repo_root: Absolute repository root directory, or ``None``.

    Returns:
        A repo-relative path string (e.g. ``"worktrees/123-fix"``), or
        the original *path* if it cannot be made relative.

    """
    if not path:
        return path
    if repo_root is None:
        # Benign: an absolute path is a correct, working fallback. Logged at
        # DEBUG so it only surfaces under -v/--verbose rather than as routine
        # WARNING noise on every default run (#1556).
        _prompts_logger.debug(
            "repo_root not provided; injecting absolute path into prompt: %s", path
        )
        return path
    try:
        return str(Path(path).relative_to(repo_root))
    except ValueError:
        # Benign: cross-repo paths (e.g. the Mnemosyne marketplace) are
        # expected and the absolute path works. DEBUG, not WARNING (#1556).
        _prompts_logger.debug(
            "Path %r is not under repo_root %r; injecting absolute path into prompt.",
            path,
            repo_root,
        )
        return path


def _iteration_label(iteration: int) -> str:
    """Return a human-readable iteration label for review prompts."""
    return {0: "R0 (Initial review)", 1: "R1 (Re-review)", 2: "R2 (Final review)"}.get(
        iteration, f"R{iteration}"
    )


def _iteration_guidance(iteration: int) -> str:
    """Return guidance text emphasizing the iteration's role."""
    return PromptCatalog.current().render("shared/iteration_guidance.j2", iteration=iteration)


def _prior_review_block(
    prior_review: str | None,
    fenced: FencedContent | None = None,
    *,
    label: str = "PRIOR_REVIEW",
) -> str:
    """Format the prior review (if any) as a context block."""
    if not prior_review:
        return ""
    body = fenced.fence(label, prior_review) if fenced is not None else prior_review
    return PromptCatalog.current().render("shared/prior_review_block.j2", body=body)


# Token-reduction directive (#1082). Composed into every agent prompt via
# template-context injection. The GitHub-output carve-out MUST stay the first
# line so brevity never truncates final
# artifacts (see learn-agents-fabricate-closes-issue-numbers.md). The
# no-early-exit clause is bounded to *transient* external state so agents do
# NOT spin on permanent failures (auth, 4xx) — see
# swarm-agents-quit-early-on-polling.md.
def get_terse_output_directive(*, terminal_output_contract: str | None = None) -> str:
    """Render the shared terse-output directive from the active catalog.

    Decision authority belongs to the workflow's durable state, never a terse
    textual verdict. Callers can supply a terminal-output contract without
    duplicating the rest of this directive.
    """
    return PromptCatalog.current().render(
        "shared/terse_output_directive.j2",
        terminal_output_contract=terminal_output_contract,
    )
