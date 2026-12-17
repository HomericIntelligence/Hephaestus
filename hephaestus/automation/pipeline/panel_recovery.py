"""Shared dedup emission for review-panel recovery metrics."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from hephaestus.automation.observability import emit_panel_recovery

from .stage_base import StageContext
from .work_item import WorkItem


def emit_panel_incompatible_once(
    item: WorkItem,
    ctx: StageContext,
    *,
    stage: str,
    marker_key: str,
    round_id: str,
    source_digest: str,
    policy: Any,
    cause: str,
) -> None:
    """Emit an incompatible recovery once per round, source, policy, and cause."""
    policy_payload = policy.to_dict() if hasattr(policy, "to_dict") else policy
    encoded = json.dumps(
        {
            "round_id": round_id,
            "source_digest": source_digest,
            "policy": policy_payload,
            "cause": cause,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    marker = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]
    seen = item.payload.get(marker_key)
    if not isinstance(seen, set):
        seen = set()
        item.payload[marker_key] = seen
    if marker in seen:
        return
    seen.add(marker)
    emit_panel_recovery(ctx, stage=stage, outcome="incompatible")
