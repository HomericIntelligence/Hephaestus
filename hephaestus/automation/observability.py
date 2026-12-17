"""Bounded review-panel and review-coverage metrics for the automation layer.

The module reuses :class:`hephaestus.observability.metrics.MetricsRegistry`.
Metric labels carry only bounded stage, slot, decision, reason, outcome, site,
result, and failure-class values. The module never receives review text,
prompts, thread bodies, diff content, tokens, or secrets.

Every emission helper is a no-op when the stage context has no metrics
registry. An invalid label value is ignored with a warning so a malformed item
cannot stop a review round.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Final

logger = logging.getLogger(__name__)

STAGE_PLAN_REVIEW: Final[str] = "plan-review"
STAGE_PR_REVIEW: Final[str] = "pr-review"

_STAGE_LABELS: Final[frozenset[str]] = frozenset({STAGE_PLAN_REVIEW, STAGE_PR_REVIEW})
_SOURCE_LABELS: Final[frozenset[str]] = frozenset({"fresh", "resume"})
_SLOT_LABELS: Final[frozenset[str]] = frozenset(f"slot-{index}" for index in range(4))
_DECISION_LABELS: Final[frozenset[str]] = frozenset({"unchanged", "delta", "base_interaction"})
_SITE_LABELS: Final[frozenset[str]] = frozenset({"gate", "merge_admission"})
_OUTCOME_LABELS: Final[frozenset[str]] = frozenset({"compatible", "incompatible"})
_RESULT_LABELS: Final[frozenset[str]] = frozenset({"ok", "failed"})
_FAILURE_CLASS_LABELS: Final[frozenset[str]] = frozenset(
    {
        "agent_error",
        "agent_job_failed",
        "timeout",
        "provider_unavailable",
        "empty_output",
        "empty_aggregate",
        "invalid_request",
        "aggregate_input_exceeded",
        "aggregate_output_too_large",
        "invalid_verdict",
        "deadline_exceeded",
        "other",
    }
)
_FULL_REASON_LABELS: Final[frozenset[str]] = frozenset(
    {
        "no compatible coverage record",
        "coverage record belongs to a different pull request",
        "coverage record belongs to a different review backend",
        "the canonical review is not readable",
        "the current snapshot evidence is incomplete",
        "the changed content cannot be mapped to a safe delta",
    }
)
_DECISION_REASON_LABELS: Final[frozenset[str]] = frozenset(
    {
        "the current content and base interaction are covered",
        "the base moved without changing content that the pull request uses",
        "the base changed content that the pull request uses",
        "the head changed in a classifiable text-only way",
    }
)
_UNCOVERED_REASON_LABELS: Final[frozenset[str]] = frozenset(
    {
        "the current review content was not captured",
        "coverage evaluation failed",
        "merge admission uncovered",
    }
)
_ROUND_START = "hephaestus_review_panel_round_start_total"
_ROUND_COMPLETE = "hephaestus_review_panel_round_complete_total"
_ROUND_CANCEL = "hephaestus_review_panel_round_cancel_total"
_PARTICIPANT_SUCCESS = "hephaestus_review_panel_participant_success_total"
_PARTICIPANT_FAILURE = "hephaestus_review_panel_participant_failure_total"
_PARTICIPANT_RETRY = "hephaestus_review_panel_participant_retry_total"
_AGGREGATION_SUCCESS = "hephaestus_review_panel_aggregation_success_total"
_AGGREGATION_FAILURE = "hephaestus_review_panel_aggregation_failure_total"
_DEADLINE_EXPIRY = "hephaestus_review_panel_deadline_expiry_total"
_PUBLICATION = "hephaestus_review_panel_publication_total"
_COVERAGE_DECISION = "hephaestus_review_coverage_decision_total"
_COVERAGE_FULL_FALLBACK = "hephaestus_review_coverage_full_fallback_total"
_COVERAGE_UNCOVERED = "hephaestus_review_coverage_uncovered_total"
_RECOVERY = "hephaestus_review_recovery_total"


@dataclass(frozen=True, slots=True)
class _MetricSpec:
    """Describe one bounded counter family."""

    help_text: str
    allowed_labels: dict[str, frozenset[str]]
    series_cap: int


_METRIC_SPECS: Final[dict[str, _MetricSpec]] = {
    _ROUND_START: _MetricSpec(
        "Review-panel rounds started by stage and source.",
        {"stage": _STAGE_LABELS, "source": _SOURCE_LABELS},
        4,
    ),
    _ROUND_COMPLETE: _MetricSpec(
        "Completed review-panel rounds by stage.",
        {"stage": _STAGE_LABELS},
        2,
    ),
    _ROUND_CANCEL: _MetricSpec(
        "Cancelled review-panel rounds by stage.",
        {"stage": _STAGE_LABELS},
        2,
    ),
    _PARTICIPANT_SUCCESS: _MetricSpec(
        "Successful review-panel participant slots by stage.",
        {"stage": _STAGE_LABELS, "slot": _SLOT_LABELS},
        8,
    ),
    _PARTICIPANT_FAILURE: _MetricSpec(
        "Failed review-panel participant slots by stage, slot, and failure class.",
        {
            "stage": _STAGE_LABELS,
            "slot": _SLOT_LABELS,
            "failure_class": _FAILURE_CLASS_LABELS,
        },
        96,
    ),
    _PARTICIPANT_RETRY: _MetricSpec(
        "Retried review-panel participant slots by stage.",
        {"stage": _STAGE_LABELS, "slot": _SLOT_LABELS},
        8,
    ),
    _AGGREGATION_SUCCESS: _MetricSpec(
        "Successful review-panel aggregations by stage.",
        {"stage": _STAGE_LABELS},
        2,
    ),
    _AGGREGATION_FAILURE: _MetricSpec(
        "Failed review-panel aggregations by stage and failure class.",
        {"stage": _STAGE_LABELS, "failure_class": _FAILURE_CLASS_LABELS},
        24,
    ),
    _DEADLINE_EXPIRY: _MetricSpec(
        "Expired review-panel round deadlines by stage.",
        {"stage": _STAGE_LABELS},
        2,
    ),
    _PUBLICATION: _MetricSpec(
        "Host review publication results by stage.",
        {"stage": _STAGE_LABELS, "result": _RESULT_LABELS},
        4,
    ),
    _COVERAGE_DECISION: _MetricSpec(
        "Review coverage decisions by kind and reason.",
        {"decision": _DECISION_LABELS, "reason": _DECISION_REASON_LABELS},
        4,
    ),
    _COVERAGE_FULL_FALLBACK: _MetricSpec(
        "Review coverage full-review fallbacks by reason.",
        {"reason": _FULL_REASON_LABELS},
        6,
    ),
    _COVERAGE_UNCOVERED: _MetricSpec(
        "Uncovered review content refused without a coverage decision, or at merge admission.",
        {"site": _SITE_LABELS, "reason": _UNCOVERED_REASON_LABELS},
        6,
    ),
    _RECOVERY: _MetricSpec(
        "Review-panel state recoveries by stage and outcome.",
        {"stage": _STAGE_LABELS, "outcome": _OUTCOME_LABELS},
        4,
    ),
}


def _registry(ctx: object) -> Any | None:
    """Return the metrics registry supplied by the stage context, if any."""
    getter = getattr(ctx, "metrics_registry", None)
    if not callable(getter):
        return None
    return getter()


def _record(ctx: object, metric: str, **labels: object) -> None:
    """Validate bounded labels and increment one counter."""
    spec = _METRIC_SPECS[metric]
    if set(labels) != set(spec.allowed_labels):
        logger.warning("review metric %s skipped: label set does not match", metric)
        return
    for label_name, value in labels.items():
        domain = spec.allowed_labels[label_name]
        if not isinstance(value, str) or value not in domain:
            logger.warning(
                "review metric %s skipped: label %s is outside its bounded domain",
                metric,
                label_name,
            )
            return
    registry = _registry(ctx)
    if registry is None:
        return
    registry.counter(
        metric,
        spec.help_text,
        allowed_labels=spec.allowed_labels,
        series_cap=spec.series_cap,
    ).inc(labels=labels)


def normalize_failure_class(value: object) -> str:
    """Return one bounded failure class for a panel metric label."""
    if isinstance(value, str) and value in _FAILURE_CLASS_LABELS:
        return value
    return "other"


def emit_panel_round_start(ctx: object, *, stage: str, source: str) -> None:
    """Record one review-panel round start."""
    _record(ctx, _ROUND_START, stage=stage, source=source)


def emit_panel_round_complete(ctx: object, *, stage: str) -> None:
    """Record one completed review-panel round."""
    _record(ctx, _ROUND_COMPLETE, stage=stage)


def emit_panel_round_cancel(ctx: object, *, stage: str) -> None:
    """Record one cancelled review-panel round."""
    _record(ctx, _ROUND_CANCEL, stage=stage)


def emit_panel_participant_success(ctx: object, *, stage: str, slot: str) -> None:
    """Record one successful participant slot."""
    _record(ctx, _PARTICIPANT_SUCCESS, stage=stage, slot=slot)


def emit_panel_participant_failure(
    ctx: object, *, stage: str, slot: str, failure_class: str
) -> None:
    """Record one failed participant slot."""
    _record(
        ctx,
        _PARTICIPANT_FAILURE,
        stage=stage,
        slot=slot,
        failure_class=failure_class,
    )


def emit_panel_participant_retry(ctx: object, *, stage: str, slot: str) -> None:
    """Record one authorized participant retry."""
    _record(ctx, _PARTICIPANT_RETRY, stage=stage, slot=slot)


def emit_panel_aggregation_success(ctx: object, *, stage: str) -> None:
    """Record one successful aggregation."""
    _record(ctx, _AGGREGATION_SUCCESS, stage=stage)


def emit_panel_aggregation_failure(ctx: object, *, stage: str, failure_class: str) -> None:
    """Record one failed aggregation."""
    _record(ctx, _AGGREGATION_FAILURE, stage=stage, failure_class=failure_class)


def emit_panel_deadline_expiry(ctx: object, *, stage: str) -> None:
    """Record one expired panel deadline."""
    _record(ctx, _DEADLINE_EXPIRY, stage=stage)


def emit_panel_publication(ctx: object, *, stage: str, result: str) -> None:
    """Record one host review publication result."""
    _record(ctx, _PUBLICATION, stage=stage, result=result)


def emit_coverage_decision(ctx: object, *, decision: str, reason: str) -> None:
    """Record one reuse-capable coverage decision."""
    _record(ctx, _COVERAGE_DECISION, decision=decision, reason=reason)


def emit_coverage_full_fallback(ctx: object, *, reason: str) -> None:
    """Record one conservative full-review fallback."""
    _record(ctx, _COVERAGE_FULL_FALLBACK, reason=reason)


def emit_coverage_uncovered(ctx: object, *, site: str, reason: str) -> None:
    """Record one uncovered-content admission refusal."""
    _record(ctx, _COVERAGE_UNCOVERED, site=site, reason=reason)


def emit_panel_recovery(ctx: object, *, stage: str, outcome: str) -> None:
    """Record one panel-state recovery outcome."""
    _record(ctx, _RECOVERY, stage=stage, outcome=outcome)


__all__ = [
    "STAGE_PLAN_REVIEW",
    "STAGE_PR_REVIEW",
    "emit_coverage_decision",
    "emit_coverage_full_fallback",
    "emit_coverage_uncovered",
    "emit_panel_aggregation_failure",
    "emit_panel_aggregation_success",
    "emit_panel_deadline_expiry",
    "emit_panel_participant_failure",
    "emit_panel_participant_retry",
    "emit_panel_participant_success",
    "emit_panel_publication",
    "emit_panel_recovery",
    "emit_panel_round_cancel",
    "emit_panel_round_complete",
    "emit_panel_round_start",
    "normalize_failure_class",
]
