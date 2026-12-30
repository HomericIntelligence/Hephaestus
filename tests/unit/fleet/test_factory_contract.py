"""Check the closed factory dispatch, routing, and merge-risk contract."""

from __future__ import annotations

import pytest

from hephaestus.fleet.factory_contract import (
    DISPATCH_SCHEMA,
    ROLE_ARTIFACT_KINDS,
    WORK_ROLES,
    FactoryDispatch,
    classify_merge_risk,
    dispatch_subject,
    json_object,
    parse_dispatch,
    parse_dispatch_subject,
    validate_artifact,
    validate_verdict,
)

pytestmark = pytest.mark.precommit

_SHA = "a" * 40
_DIGEST = "sha256:" + "b" * 64


def dispatch_payload(**overrides: object) -> dict[str, object]:
    """Return one complete valid dispatch payload."""
    payload: dict[str, object] = {
        "schema": DISPATCH_SCHEMA,
        "taskId": "task-0001",
        "repository": "owner/name",
        "issue": 42,
        "state": "state:needs-research",
        "generation": 2,
        "attempt": 1,
        "role": "research",
        "rework": False,
        "artifact": _DIGEST,
        "artifacts": {"research": _DIGEST},
        "approvals": {"research": False, "plan": False, "implementation": False},
        "lastVerdict": None,
        "outboxId": "outbox-0001",
    }
    payload.update(overrides)
    return payload


def test_parse_dispatch_accepts_exact_valid_payload() -> None:
    """A valid role dispatch maps every field without loss."""
    parsed = parse_dispatch(
        dispatch_payload(),
        expected_role="research",
        expected_task_id="task-0001",
    )
    assert parsed == FactoryDispatch(
        task_id="task-0001",
        repository="owner/name",
        issue=42,
        state="state:needs-research",
        generation=2,
        attempt=1,
        role="research",
        rework=False,
        artifact=_DIGEST,
        artifacts={"research": _DIGEST},
        approvals={"research": False, "plan": False, "implementation": False},
        last_verdict=None,
        outbox_id="outbox-0001",
    )


def test_parse_dispatch_keeps_optional_verdict_and_empty_artifact() -> None:
    """A rework dispatch carries its prior verdict and may omit an artifact."""
    payload = dispatch_payload(
        role="plan",
        artifact="",
        lastVerdict={"kind": "plan-no-go", "findingsRef": "https://example.test/1"},
    )
    payload["rework"] = True
    parsed = parse_dispatch(payload)
    assert parsed.artifact == ""
    assert parsed.rework is True
    assert parsed.last_verdict is not None
    assert parsed.last_verdict["kind"] == "plan-no-go"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema", "hi/agamemnon/other/v1"),
        ("taskId", ""),
        ("taskId", "../escape"),
        ("repository", "owner"),
        ("repository", "owner/name/extra"),
        ("repository", "owner/../name"),
        ("issue", 0),
        ("issue", True),
        ("state", "ready"),
        ("state", "state:UPPER"),
        ("generation", 0),
        ("attempt", -1),
        ("role", "review"),
        ("rework", "false"),
        ("artifact", "with space"),
        ("artifact", "x" * 513),
        ("artifacts", []),
        ("artifacts", {"k": 1}),
        ("approvals", {"plan": 1}),
        ("approvals", []),
        ("lastVerdict", []),
        ("lastVerdict", {"bad": float("nan")}),
        ("outboxId", ""),
    ],
)
def test_parse_dispatch_rejects_malformed_fields(field: str, value: object) -> None:
    """Each malformed dispatch field fails closed with a stable message."""
    with pytest.raises(ValueError):
        parse_dispatch(dispatch_payload(**{field: value}))


def test_parse_dispatch_rejects_missing_and_unknown_fields() -> None:
    """The dispatch shape is exact; neither missing nor extra fields pass."""
    missing = dispatch_payload()
    del missing["outboxId"]
    with pytest.raises(ValueError, match="missing or unknown"):
        parse_dispatch(missing)
    with pytest.raises(ValueError, match="missing or unknown"):
        parse_dispatch(dispatch_payload(extra="field"))


def test_parse_dispatch_rejects_non_object_and_mismatched_routing() -> None:
    """Non-objects and role or task mismatches are rejected."""
    with pytest.raises(ValueError, match="not an object"):
        parse_dispatch(["not", "an", "object"])
    with pytest.raises(ValueError, match="does not match worker"):
        parse_dispatch(dispatch_payload(), expected_role="plan")
    with pytest.raises(ValueError, match="does not match subject"):
        parse_dispatch(dispatch_payload(), expected_task_id="task-0002")


def test_parse_dispatch_bounds_collection_sizes() -> None:
    """Oversized maps and payloads are rejected before use."""
    with pytest.raises(ValueError, match="artifacts"):
        parse_dispatch(dispatch_payload(artifacts={f"k{i}": "v" for i in range(33)}))
    with pytest.raises(ValueError, match="approvals"):
        parse_dispatch(dispatch_payload(approvals={f"k{i}": True for i in range(17)}))
    with pytest.raises(ValueError, match="lastVerdict"):
        parse_dispatch(dispatch_payload(lastVerdict={"blob": "x" * 70_000}))


@pytest.mark.parametrize("role", sorted(WORK_ROLES))
def test_dispatch_subject_round_trips_for_every_role(role: str) -> None:
    """Each role has one addressable subject that parses back exactly."""
    subject = dispatch_subject(role, "task-0001")
    assert subject == f"hi.myrmidon.pipeline.{role}.task.task-0001"
    assert parse_dispatch_subject(subject) == (role, "task-0001")


@pytest.mark.parametrize(
    "subject",
    [
        "hi.myrmidon.pipeline.review.task.task-0001",
        "hi.myrmidon.pipeline.plan.task.",
        "hi.other.pipeline.plan.task.task-0001",
    ],
)
def test_parse_dispatch_subject_rejects_unknown_subjects(subject: str) -> None:
    """Only role-addressed factory subjects are recognized."""
    with pytest.raises(ValueError, match="not a factory dispatch subject"):
        parse_dispatch_subject(subject)


def test_dispatch_subject_rejects_bad_inputs() -> None:
    """Invalid roles and task identifiers fail before building a subject."""
    with pytest.raises(ValueError, match="invalid factory role"):
        dispatch_subject("review", "task-0001")
    with pytest.raises(ValueError, match="invalid factory task identifier"):
        dispatch_subject("plan", "../task")


@pytest.mark.parametrize(("role", "kind"), sorted(ROLE_ARTIFACT_KINDS.items()))
def test_validate_artifact_accepts_role_artifact(role: str, kind: str) -> None:
    """Each role records only its admitted artifact kind."""
    validate_artifact(role, kind, _SHA)


def test_validate_artifact_rejects_mismatches() -> None:
    """Wrong role, wrong kind, and empty artifact values fail."""
    with pytest.raises(ValueError, match="invalid factory role"):
        validate_artifact("review", "pr-head", _SHA)
    with pytest.raises(ValueError, match="does not match role"):
        validate_artifact("research", "pr-head", _DIGEST)
    with pytest.raises(ValueError, match="artifact is invalid"):
        validate_artifact("plan", "plan-digest", "has space")


def test_validate_verdict_enforces_role_matrix() -> None:
    """Each role records only its own verdict kinds."""
    validate_verdict("research", "research-go")
    validate_verdict("plan", "plan-no-go")
    validate_verdict("implementation", "implementation-no-go")
    validate_verdict("drive-green", "implementation-no-go")
    with pytest.raises(ValueError, match="does not match role"):
        validate_verdict("research", "plan-go")
    with pytest.raises(ValueError, match="does not match role"):
        validate_verdict("review", "implementation-go")


def test_classify_merge_risk_allows_low_risk_code_and_docs() -> None:
    """Ordinary source, tests, and non-ADR docs allow autonomous merge."""
    decision = classify_merge_risk(
        ["src/app.py", "tests/test_app.py", "docs/guide.md", "README.md"]
    )
    assert decision.autonomous is True
    assert decision.reasons == ()


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("docs/adr/028-new.md", "protected_path"),
        (".github/workflows/ci.yml", "protected_path"),
        ("configs/nats/server.conf", "protected_path"),
        ("configs/nomad/client.hcl", "protected_path"),
        (".gitmodules", "protected_path"),
        ("secrets/token.txt", "secret_path"),
        (".env", "secret_path"),
        ("config/credentials.json", "secret_path"),
        ("certs/server.pem", "secret_path"),
        ("deploy/service.key", "secret_path"),
        ("nested/AWS_SECRET.txt", "secret_path"),
    ],
)
def test_classify_merge_risk_denies_protected_and_secret_paths(path: str, reason: str) -> None:
    """Protected and credential paths always deny autonomous merge."""
    decision = classify_merge_risk([path])
    assert decision.autonomous is False
    assert reason in decision.reasons


def test_classify_merge_risk_applies_configured_and_submodule_paths() -> None:
    """Configured protected paths and submodule directories deny merge."""
    configured = classify_merge_risk(
        ["terraform/prod/main.tf"],
        protected_paths=("terraform/",),
    )
    assert configured.autonomous is False
    assert configured.reasons == ("protected_path",)
    submodule = classify_merge_risk(
        ["shared/Hephaestus/hephaestus/x.py"],
        submodule_prefixes=("shared/Hephaestus",),
    )
    assert submodule.autonomous is False
    assert submodule.reasons == ("submodule_change",)


def test_classify_merge_risk_denies_empty_invalid_and_escalated() -> None:
    """Empty path lists, invalid paths, and model escalation deny merge."""
    assert classify_merge_risk([]).reasons == ("no_changed_paths",)
    invalid = classify_merge_risk(["../escape", "/absolute", "a//b"])
    assert invalid.autonomous is False
    assert invalid.reasons == ("invalid_path",)
    escalated = classify_merge_risk(["src/app.py"], model_escalated=True)
    assert escalated.autonomous is False
    assert escalated.reasons == ("model_escalated",)


def test_classify_merge_risk_combines_sorted_reason_codes() -> None:
    """Multiple denials report one stable, sorted reason tuple."""
    decision = classify_merge_risk(
        ["secrets/a.txt", "docs/adr/001.md", "src/app.py"],
        model_escalated=True,
    )
    assert decision.autonomous is False
    assert decision.reasons == ("model_escalated", "protected_path", "secret_path")


def test_json_object_returns_bounded_copy() -> None:
    """Findings objects are copied and bounded."""
    source = {"finding": "missing test"}
    result = json_object(source)
    assert result == source
    assert result is not source
    with pytest.raises(ValueError, match="findings are invalid"):
        json_object({"value": float("nan")})
    with pytest.raises(ValueError, match="findings are invalid"):
        json_object({"blob": "x" * 70_000})
