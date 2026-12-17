"""Tests for durable plan-review conversation state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hephaestus.agents.execution_policy import AgentRole
from hephaestus.agents.pi_session import create_pi_binding
from hephaestus.automation.plan_review_session import (
    PlanReviewSessionLostError,
    PlanReviewSessionStore,
    decomposition_generation_session_key,
    decomposition_review_session_key,
    stream_session_key,
)


def _store(tmp_path: Path) -> PlanReviewSessionStore:
    return PlanReviewSessionStore(lambda: tmp_path)


def test_cycle_recovery_preserves_session_and_complete_transcript(tmp_path: Path) -> None:
    """A restarted runner resumes the same cycle and complete review history."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=639,
        provider="codex",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": "medium"},
        cwd=tmp_path / "worktree",
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )
    store.bind_session(record.cycle_id, "opaque-provider-session")
    store.append_artifact(
        record.cycle_id,
        kind="review",
        content="finding from round zero",
        round_index=0,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )
    store.append_artifact(
        record.cycle_id,
        kind="review",
        content="finding from round zero",
        round_index=0,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )
    store.append_artifact(
        record.cycle_id,
        kind="amendment",
        content="revised plan",
        round_index=0,
        plan_revision=2,
        plan_fingerprint="plan-v2",
    )

    restarted = _store(tmp_path).recover_active(repo="org/repo", issue=639)

    assert restarted is not None
    assert restarted.cycle_id == record.cycle_id
    assert restarted.session_id == "opaque-provider-session"
    assert restarted.plan_revision == 2
    assert restarted.plan_fingerprint == "plan-v2"
    assert [artifact.kind for artifact in restarted.artifacts] == ["review", "amendment"]
    assert "finding from round zero" in store.transcript(restarted.cycle_id)
    assert "revised plan" in store.transcript(restarted.cycle_id)


def test_cycle_recovery_preserves_provider_binding(tmp_path: Path) -> None:
    """Provider-specific resume state survives a process restart."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=2766,
        provider="pi",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )
    binding = create_pi_binding(
        session_id="opaque-pi-session",
        cwd=tmp_path,
        role=AgentRole.PLAN_REVIEWER,
        model="reviewer",
        state_reference="private-state-ref",
    )

    store.bind_session(record.cycle_id, binding.session_id, binding)

    restarted = _store(tmp_path).recover_active(repo="org/repo", issue=2766)
    assert restarted is not None
    assert restarted.session_binding == binding.to_json()


def test_cycle_recovery_preserves_a_provider_native_model_default(tmp_path: Path) -> None:
    """A durable cycle can keep an explicit provider-native model default."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=2767,
        provider="opencode",
        model="",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    restarted = _store(tmp_path).recover_active(repo="org/repo", issue=2767)

    assert restarted is not None
    assert restarted.cycle_id == record.cycle_id
    assert restarted.reviewer_model == ""


def test_cycle_recovery_preserves_an_arbitrary_reasoning_effort(tmp_path: Path) -> None:
    """Durable model metadata accepts provider-defined effort names."""
    store = _store(tmp_path)
    store.start_cycle(
        repo="org/repo",
        issue=2799,
        provider="opencode",
        model="private/provider:model",
        reviewer_config={
            "model_selection_format": 1,
            "reasoning_effort": "future-effort",
        },
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    restarted = _store(tmp_path).recover_active(repo="org/repo", issue=2799)

    assert restarted is not None
    assert restarted.reviewer_config["reasoning_effort"] == "future-effort"


@pytest.mark.parametrize(
    "reviewer_config",
    [
        {"model_selection_format": True, "reasoning_effort": "high"},
        {"model_selection_format": 1, "reasoning_effort": []},
        {"model_selection_format": 1, "reasoning_effort": " padded"},
        {"model_selection_format": 1, "reasoning_effort": "padded "},
    ],
)
def test_cycle_recovery_rejects_invalid_model_selection_metadata(
    reviewer_config: dict[str, object], tmp_path: Path
) -> None:
    """A malformed durable model selection must fail closed."""
    store = _store(tmp_path)
    store.start_cycle(
        repo="org/repo",
        issue=2768,
        provider="opencode",
        model="model",
        reviewer_config=reviewer_config,
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    with pytest.raises(PlanReviewSessionLostError, match=r"reviewer .* invalid"):
        _store(tmp_path).recover_active(repo="org/repo", issue=2768)


@pytest.mark.parametrize(
    ("provider", "model", "reviewer_config"),
    [
        ("unknown", "model", {}),
        ("codex", "", {}),
        ("opencode", "", {}),
        ("claude", " model", {"model_selection_format": 1, "reasoning_effort": ""}),
        ("pi", "model", {}),
    ],
)
def test_cycle_recovery_rejects_invalid_provider_model_selection_tuple(
    provider: str,
    model: str,
    reviewer_config: dict[str, object],
    tmp_path: Path,
) -> None:
    """Provider, model, and selection format must form one valid identity."""
    store = _store(tmp_path)
    store.start_cycle(
        repo="org/repo",
        issue=2769,
        provider=provider,
        model=model,
        reviewer_config=reviewer_config,
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    with pytest.raises(PlanReviewSessionLostError, match=r"reviewer .*selection.*invalid"):
        _store(tmp_path).recover_active(repo="org/repo", issue=2769)


def test_separate_issues_cycles_and_reset_do_not_share_state(tmp_path: Path) -> None:
    """Issue/cycle isolation and explicit reset always create a new identity."""
    store = _store(tmp_path)
    first = store.start_cycle(
        repo="org/repo",
        issue=1,
        provider="claude",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="a",
    )
    other = store.start_cycle(
        repo="org/repo",
        issue=2,
        provider="claude",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="b",
    )
    reset = store.start_cycle(
        repo="org/repo",
        issue=1,
        provider="claude",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="a",
        reset=True,
    )

    assert len({first.cycle_id, other.cycle_id, reset.cycle_id}) == 3
    assert store.recover_active(repo="org/repo", issue=1) == reset


def test_missing_or_tampered_resume_state_fails_closed(tmp_path: Path) -> None:
    """Durable evidence loss never falls back to a fresh reviewer."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=1,
        provider="codex",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="a",
    )
    store.bind_session(record.cycle_id, "opaque")
    store.append_artifact(
        record.cycle_id,
        kind="review",
        content="review",
        round_index=0,
        plan_revision=1,
        plan_fingerprint="a",
    )
    artifact_path = store.artifact_path(record.cycle_id, 0)
    artifact_path.write_text("tampered", encoding="utf-8")

    with pytest.raises(PlanReviewSessionLostError, match="artifact"):
        store.transcript(record.cycle_id)

    active_path = store.active_path("org/repo", 1)
    active_path.write_text(json.dumps({"cycle_id": "missing"}), encoding="utf-8")
    with pytest.raises(PlanReviewSessionLostError, match="missing"):
        store.recover_active(repo="org/repo", issue=1)


def test_malformed_cycle_record_fails_closed(tmp_path: Path) -> None:
    """A syntactically valid but invalid journal cannot be resumed."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=1,
        provider="codex",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="a",
    )
    path = store.record_path(record.cycle_id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["state"] = "silently-start-fresh"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PlanReviewSessionLostError, match="state"):
        store.recover_active(repo="org/repo", issue=1)


def test_explicit_reset_recovers_from_recovery_required_state(tmp_path: Path) -> None:
    """Only an explicit reset may replace a terminally lost conversation."""
    store = _store(tmp_path)
    lost = store.start_cycle(
        repo="org/repo",
        issue=1,
        provider="codex",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="a",
    )
    store.mark_recovery_required(lost.cycle_id)
    with pytest.raises(PlanReviewSessionLostError, match="recovery-required"):
        store.recover_active(repo="org/repo", issue=1)

    replacement = store.start_cycle(
        repo="org/repo",
        issue=1,
        provider="codex",
        model="reviewer",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="a",
        reset=True,
    )
    assert replacement.cycle_id != lost.cycle_id
    assert store.recover_active(repo="org/repo", issue=1) == replacement


@pytest.mark.parametrize("provider", ["claude", "codex", "pi", "opencode"])
def test_cycle_can_store_tool_default_model(provider: str, tmp_path: Path) -> None:
    """Every supported tool can own an omitted model selection."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=77,
        provider=provider,
        model="",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan",
    )
    assert store.recover_active(repo="org/repo", issue=77) == record


@pytest.mark.parametrize(
    "provider,model,effort",
    [("claude", "MyModel", ""), ("codex", "Other", ""), ("codex", "MyModel", "high")],
)
def test_existing_cycle_requires_reset_for_new_selection(
    provider: str, model: str, effort: str, tmp_path: Path
) -> None:
    """A saved review conversation cannot change tool, model, or effort."""
    store = _store(tmp_path)
    store.start_cycle(
        repo="org/repo",
        issue=77,
        provider="codex",
        model="MyModel",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path,
        plan_revision=1,
        plan_fingerprint="plan",
    )
    with pytest.raises(PlanReviewSessionLostError, match="selection"):
        store.start_cycle(
            repo="org/repo",
            issue=77,
            provider=provider,
            model=model,
            reviewer_config={"model_selection_format": 1, "reasoning_effort": effort},
            cwd=tmp_path,
            plan_revision=2,
            plan_fingerprint="new-plan",
        )


def test_decomposition_session_roles_are_separate_one_shot_identities() -> None:
    """Generation and review one-shot keys never collide with the review cycle."""
    epoch = "a" * 64
    digest = "b" * 64

    generation = decomposition_generation_session_key(epoch)
    review = decomposition_review_session_key(epoch, digest)

    assert generation.startswith("plan-decomposition-generator:")
    assert review.startswith("plan-decomposition-reviewer:")
    assert generation != review
    assert epoch in generation
    assert digest in review


def test_decomposition_session_keys_reject_malformed_identities() -> None:
    """A malformed epoch or digest cannot forge a session identity."""
    with pytest.raises(ValueError):
        decomposition_generation_session_key("short")
    with pytest.raises(ValueError):
        decomposition_generation_session_key("Z" * 64)
    with pytest.raises(ValueError):
        decomposition_review_session_key("a" * 64, "nope")
    with pytest.raises(ValueError):
        decomposition_review_session_key("a" * 64, "B" * 64)


def test_panel_streams_recover_independently(tmp_path: Path) -> None:
    """Each participant and the aggregate keep a separate durable transcript."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    first = store.start_stream(
        stream_key="plan-review:cycle-1:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    second = store.start_stream(
        stream_key="plan-review:cycle-1:participant:slot-1",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    aggregate = store.start_stream(
        stream_key="plan-review:cycle-1:round:1:aggregate",
        role="aggregate",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    store.bind_stream_session(first.stream_key, "session-0")
    store.bind_stream_session(second.stream_key, "session-1")
    store.bind_stream_session(aggregate.stream_key, "session-aggregate")
    for stream, text in (
        (first, "participant zero finding"),
        (second, "participant one finding"),
        (aggregate, "aggregate finding"),
    ):
        store.append_stream_artifact(
            stream.stream_key,
            kind="review",
            content=text,
            round_index=0,
            plan_revision=1,
            plan_fingerprint="plan-v1",
        )

    restarted = _store(tmp_path)
    recovered_first = restarted.recover_stream(first.stream_key)
    recovered_second = restarted.recover_stream(second.stream_key)
    recovered_aggregate = restarted.recover_stream(aggregate.stream_key)

    assert recovered_first is not None and recovered_first.session_id == "session-0"
    assert recovered_second is not None and recovered_second.session_id == "session-1"
    assert recovered_aggregate is not None
    assert recovered_aggregate.session_id == "session-aggregate"
    assert restarted.stream_transcript(first.stream_key) == "participant zero finding"
    assert restarted.stream_transcript(second.stream_key) == "participant one finding"
    assert restarted.stream_transcript(aggregate.stream_key) == "aggregate finding"


def test_stream_revision_change_rotates_the_session_identity(tmp_path: Path) -> None:
    """A new plan revision never starts a session under the old identity."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    original = store.start_stream(
        stream_key="plan-review:cycle-4:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    store.bind_stream_session(original.stream_key, "old-session")
    store.append_stream_artifact(
        original.stream_key,
        kind="review",
        content="round one finding",
        round_index=0,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    revised = store.start_stream(
        stream_key=original.stream_key,
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=2,
        plan_fingerprint="plan-v2",
        round_index=1,
    )

    assert revised.session_id is None
    assert revised.state == "starting"
    assert revised.session_generation == original.session_generation + 1
    assert revised.session_key != original.session_key
    assert store.stream_transcript(original.stream_key) == "round one finding"


def test_stream_provider_change_starts_a_fresh_session(tmp_path: Path) -> None:
    """A changed provider starts a fresh stream session instead of resuming."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    original = store.start_stream(
        stream_key="plan-review:cycle-2:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    store.bind_stream_session(original.stream_key, "old-session")
    store.append_stream_artifact(
        original.stream_key,
        kind="review",
        content="old finding",
        round_index=0,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    changed = store.start_stream(
        stream_key=original.stream_key,
        role="participant",
        provider="codex",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )

    assert changed.session_id is None
    assert changed.provider == "codex"
    assert changed.session_generation == original.session_generation + 1
    assert changed.session_key != original.session_key
    assert store.stream_transcript(original.stream_key) == "old finding"


def test_artifact_kind_accepts_feedback_integration(tmp_path: Path) -> None:
    """The stage's feedback-integration artifact kind is a registered kind."""
    store = _store(tmp_path)
    record = store.start_cycle(
        repo="org/repo",
        issue=77,
        provider="claude",
        model="",
        reviewer_config={"model_selection_format": 1, "reasoning_effort": ""},
        cwd=tmp_path / "worktree",
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    updated = store.append_artifact(
        record.cycle_id,
        kind="feedback-integration",
        content="integrated plan",
        round_index=0,
        plan_revision=1,
        plan_fingerprint="plan-v1",
    )

    assert updated.artifacts[-1].kind == "feedback-integration"
    assert "integrated plan" in store.transcript(record.cycle_id)


def test_recovery_required_stream_starts_a_fresh_session(tmp_path: Path) -> None:
    """A lost panel provider session never resumes the old identity."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    original = store.start_stream(
        stream_key="plan-review:cycle-3:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    store.bind_stream_session(original.stream_key, "old-session")
    store.mark_stream_recovery_required(original.stream_key)

    fresh = store.start_stream(
        stream_key=original.stream_key,
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )

    assert fresh.session_id is None
    assert fresh.state == "starting"
    assert fresh.session_generation == original.session_generation + 1
    assert fresh.session_key != original.session_key


def test_stream_session_key_must_match_its_generation(tmp_path: Path) -> None:
    """An inconsistent stream identity fails closed instead of resuming."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    record = store.start_stream(
        stream_key="plan-review:cycle-5:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    path = store.stream_record_path(record.stream_key)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["session_generation"] = 2
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PlanReviewSessionLostError, match="session key"):
        store.recover_stream(record.stream_key)


def test_legacy_stream_record_loads_as_generation_one(tmp_path: Path) -> None:
    """A record written before #3948 loads as generation one.

    An unbound record has no provider transcript, so it takes the generation
    identity. A bound record keeps its bare key so its transcript still
    resumes.
    """
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    record = store.start_stream(
        stream_key="plan-review:cycle-6:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    path = store.stream_record_path(record.stream_key)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("session_generation")
    payload["session_key"] = record.stream_key
    path.write_text(json.dumps(payload), encoding="utf-8")

    legacy = store.recover_stream(record.stream_key)

    assert legacy is not None
    assert legacy.session_generation == 1
    assert legacy.session_key == record.stream_key
    assert legacy.provider_session_key == stream_session_key(record.stream_key, 1)

    store.bind_stream_session(record.stream_key, "legacy-session")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("session_generation")
    payload["session_key"] = record.stream_key
    path.write_text(json.dumps(payload), encoding="utf-8")

    bound = store.recover_stream(record.stream_key)

    assert bound is not None
    assert bound.session_key == record.stream_key
    assert bound.provider_session_key == record.stream_key
    assert bound.session_id == "legacy-session"


def test_bind_stream_session_rejects_a_different_identity(tmp_path: Path) -> None:
    """A stream never adopts a second provider session."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    record = store.start_stream(
        stream_key="plan-review:cycle-7:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    store.bind_stream_session(record.stream_key, "session-one")

    with pytest.raises(PlanReviewSessionLostError, match="different stream session"):
        store.bind_stream_session(record.stream_key, "session-two")


@pytest.mark.parametrize(
    "stream_key",
    [
        "plan-review:cycle-8:participant:slot-0",
        "plan-review:cycle-8:round:1:aggregate",
    ],
)
def test_stream_session_keys_are_valid_agent_identities(stream_key: str, tmp_path: Path) -> None:
    """Every generation keeps the key shape the provider validator accepts."""
    from hephaestus.agents.invocation_config import session_uuid

    for generation in (1, 2):
        key = stream_session_key(stream_key, generation)
        # session_uuid validates the key with _is_valid_agent and raises
        # otherwise; the aggregate shape is the regression this pins.
        assert session_uuid("Hephaestus", 3948, key, "", cwd=tmp_path)


@pytest.mark.parametrize("stream_key", ["missing-colons", "plan-review:only-one"])
def test_stream_session_key_rejects_a_malformed_key(stream_key: str) -> None:
    """A malformed stream key raises instead of returning an invalid identity."""
    with pytest.raises(ValueError, match="stream key is malformed"):
        stream_session_key(stream_key, 1)


def test_malformed_stream_key_record_fails_closed_as_session_lost(tmp_path: Path) -> None:
    """A corrupt stream key maps to PlanReviewSessionLostError, not ValueError."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    record = store.start_stream(
        stream_key="plan-review:cycle-5:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    payload = json.loads(store.stream_record_path(record.stream_key).read_text(encoding="utf-8"))
    payload["stream_key"] = "malformed"
    store.stream_record_path("malformed").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PlanReviewSessionLostError, match="session key is invalid"):
        store.load_stream("malformed")


def test_bind_stream_session_persists_the_legacy_generation_identity(tmp_path: Path) -> None:
    """Binding an unbound legacy stream records the identity the job used."""
    store = _store(tmp_path)
    config = {"model_selection_format": 1, "reasoning_effort": ""}
    record = store.start_stream(
        stream_key="plan-review:cycle-9:participant:slot-0",
        role="participant",
        provider="claude",
        model="",
        reviewer_config=config,
        plan_revision=1,
        plan_fingerprint="plan-v1",
        round_index=0,
    )
    path = store.stream_record_path(record.stream_key)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("session_generation")
    payload["session_key"] = record.stream_key
    path.write_text(json.dumps(payload), encoding="utf-8")

    store.bind_stream_session(record.stream_key, "legacy-session")

    bound = store.recover_stream(record.stream_key)

    assert bound is not None
    assert bound.session_key == stream_session_key(record.stream_key, 1)
    assert bound.provider_session_key == bound.session_key
    assert bound.session_id == "legacy-session"
