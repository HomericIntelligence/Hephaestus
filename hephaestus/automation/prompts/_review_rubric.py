"""Review-rubric accessors backed by external Jinja templates."""

from __future__ import annotations

from pathlib import Path

from hephaestus.prompts import PromptCatalog


def build_review_rubric(skills_dir: Path | None = None) -> str:
    """Render the self-contained review rubric for read-only reviewers."""
    del skills_dir
    return PromptCatalog.current().render("review_rubrics/reviewer.j2", skill_line="")


def _fragment(name: str) -> str:
    """Render one static rubric fragment through the active catalog."""
    return PromptCatalog.current().render(f"review_rubrics/{name}.j2")


def get_review_output_format() -> str:
    """Return the review verdict-format fragment."""
    return _fragment("review_output_format")


def get_plan_review_output_format() -> str:
    """Return the exact JSON verdict contract used by plan reviewers."""
    return _fragment("plan_review_output_format")


def get_plan_review_rubric() -> str:
    """Return the plan-review rubric."""
    return _fragment("plan")


def get_plan_loop_review_rubric() -> str:
    """Return the iterative plan-review rubric."""
    return _fragment("plan_loop")


def get_implementation_loop_review_rubric() -> str:
    """Return the iterative implementation-review rubric."""
    return _fragment("implementation_loop")


def get_pr_review_rubric() -> str:
    """Return the PR-review rubric."""
    return f"{build_review_rubric()}\n\n{_fragment('pr')}"


def get_full_sweep_suffix() -> str:
    """Return the final review sweep fragment."""
    return _fragment("full_sweep")


# Compatibility values retain historical imports while production prompt
# builders use the accessors above so --prompt-dir overlays every fragment.
_REVIEW_RUBRIC = build_review_rubric()
_REVIEW_OUTPUT_FORMAT = get_review_output_format()
_PR_REVIEW_RUBRIC_DIMENSIONS = _fragment("pr_dimensions")
_REVIEW_GRADING_AND_ANTI_INFLATION = _fragment("grading")
_SEVEN_PRINCIPLES_DIMENSIONS = _fragment("principles")
_PLAN_REVIEW_RUBRIC = get_plan_review_rubric()
_PLAN_LOOP_REVIEW_RUBRIC = get_plan_loop_review_rubric()
_IMPL_LOOP_REVIEW_RUBRIC = get_implementation_loop_review_rubric()
_PR_REVIEW_RUBRIC = get_pr_review_rubric()
_FULL_SWEEP_SUFFIX = get_full_sweep_suffix()

__all__ = [
    "_FULL_SWEEP_SUFFIX",
    "_IMPL_LOOP_REVIEW_RUBRIC",
    "_PLAN_LOOP_REVIEW_RUBRIC",
    "_PLAN_REVIEW_RUBRIC",
    "_PR_REVIEW_RUBRIC",
    "_PR_REVIEW_RUBRIC_DIMENSIONS",
    "_REVIEW_GRADING_AND_ANTI_INFLATION",
    "_REVIEW_OUTPUT_FORMAT",
    "_REVIEW_RUBRIC",
    "_SEVEN_PRINCIPLES_DIMENSIONS",
    "build_review_rubric",
    "get_full_sweep_suffix",
    "get_implementation_loop_review_rubric",
    "get_plan_loop_review_rubric",
    "get_plan_review_output_format",
    "get_plan_review_rubric",
    "get_pr_review_rubric",
    "get_review_output_format",
]
