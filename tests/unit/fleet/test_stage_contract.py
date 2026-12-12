"""Check the closed stage command and result contract without a live worker."""

from __future__ import annotations

import json

import pytest

from hephaestus.fleet.stage_contract import (
    STAGE_SCHEMA,
    bind_result,
    decode_object,
    digest,
    encoded,
    validate_command,
    validate_result,
)

pytestmark = pytest.mark.precommit

_BASE = "a" * 40
_HEAD = "b" * 40
_PROMPT = "0123456789abcdef0123456789abcdef"


def command(**overrides: object) -> dict[str, object]:
    """Build one valid control-to-worker command."""
    value: dict[str, object] = {
        "schema": STAGE_SCHEMA,
        "commandId": "command-0001",
        "idempotencyKey": "intent-1",
        "generation": 1,
        "repository": "owner/name",
        "issue": 3852,
        "stage": "implementation",
        "planSha256": "c" * 64,
        "baseRevision": _BASE,
        "branch": "3852-stage-contract",
        "workspaceKey": "workspace-3852",
        "promptRef": _PROMPT,
        "promptSha256": "d" * 64,
        "budgets": {"deadlineSeconds": 3600, "testTimeoutSeconds": 1800, "maxTurns": 40},
        "assignment": {
            "workerId": "worker-a",
            "poolId": "pool-a",
            "host": "worker-host",
            "allocationId": "allocation-1",
            "generation": 1,
        },
    }
    value.update(overrides)
    return value


def result(command_value: dict[str, object], **overrides: object) -> dict[str, object]:
    """Build one valid worker-to-control result that binds to the command."""
    value: dict[str, object] = {
        "schema": "hi/fleet/stage-result/v1",
        "commandId": command_value["commandId"],
        "generation": command_value["generation"],
        "outcome": "completed",
        "stage": command_value["stage"],
        "workspaceKey": command_value["workspaceKey"],
        "baseRevision": command_value["baseRevision"],
        "headRevision": _HEAD,
        "branch": command_value["branch"],
        "pullRequest": {"number": 3900, "url": "https://github.com/owner/name/pull/3900"},
        "changedPaths": ["hephaestus/fleet/stage_contract.py"],
        "tests": {
            "commandDigest": "e" * 64,
            "exitCode": 0,
            "durationSeconds": 42,
            "summaryDigest": "f" * 64,
        },
        "reasonCode": None,
        "message": None,
        "resultRef": None,
    }
    value.update(overrides)
    value["sha256"] = digest({k: v for k, v in value.items() if k != "sha256"})
    return value


@pytest.mark.parametrize(
    ("command_value", "result_value"),
    [
        (
            command(),
            result(command()),
        ),
        (
            command(stage="planning", branch=None, planSha256=None),
            result(
                command(stage="planning", branch=None, planSha256=None),
                outcome="blocked",
                reasonCode="plan_recorded",
                pullRequest=None,
                branch=None,
                changedPaths=[],
                resultRef="1" * 32,
            ),
        ),
        (
            command(stage="pr_review", branch=None),
            result(
                command(stage="pr_review", branch=None),
                outcome="blocked",
                reasonCode="review_recorded",
                headRevision=None,
                branch=None,
                pullRequest=None,
                resultRef="2" * 32,
            ),
        ),
        (
            command(),
            result(command(), outcome="failed", reasonCode="tests_failed"),
        ),
        (
            command(),
            result(command(), outcome="blocked", reasonCode="provider_unreachable"),
        ),
    ],
    ids=["implementation", "planning", "pr-review", "failed", "blocked"],
)
def test_command_and_result_round_trip(
    command_value: dict[str, object], result_value: dict[str, object]
) -> None:
    """A valid command and result survive encode and decode without change."""
    validated_command = validate_command(command_value)
    validated_result = validate_result(result_value)
    assert validated_command == command_value
    assert validated_result == result_value
    assert decode_object(encoded(command_value)) == command_value
    assert decode_object(encoded(result_value)) == result_value


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("commandId", "", "invalid stage identifier"),
        ("commandId", "/etc/passwd", "invalid stage identifier"),
        ("idempotencyKey", "a" * 129, "invalid stage identifier"),
        ("generation", 0, "invalid stage integer"),
        ("generation", True, "invalid stage integer"),
        ("issue", 0, "invalid stage integer"),
        ("repository", "owner", "invalid stage repository"),
        ("repository", "owner/name/extra", "invalid stage repository"),
        ("stage", "merge", "invalid stage name"),
        ("baseRevision", "A" * 40, "invalid stage revision"),
        ("baseRevision", "a" * 39, "invalid stage revision"),
        ("workspaceKey", "Workspace-3852", "invalid stage workspace key"),
        ("workspaceKey", "3852/build", "invalid stage workspace key"),
        ("workspaceKey", "w" * 129, "invalid stage workspace key"),
        ("promptRef", "0123456789abcdef0123456789abcde", "invalid stage reference"),
        ("promptRef", "0123456789ABCDEF0123456789ABCDEF", "invalid stage reference"),
        ("promptRef", "/tmp/prompt.json", "invalid stage reference"),
        ("promptSha256", "d" * 63, "invalid stage digest"),
        ("planSha256", "not-a-digest", "invalid stage digest"),
        ("branch", "a..b", "invalid stage branch"),
        ("branch", "a//b", "invalid stage branch"),
        ("branch", "a@{b", "invalid stage branch"),
        ("branch", "a\\b", "invalid stage branch"),
        ("branch", "feature.lock", "invalid stage branch"),
        ("branch", "HEAD", "invalid stage branch"),
        ("branch", "/foo", "invalid stage branch"),
        ("branch", "a/./b", "invalid stage branch"),
        ("branch", "/./a", "invalid stage branch"),
        ("branch", "a/.b/c", "invalid stage branch"),
        ("branch", "a/b.lock/c", "invalid stage branch"),
    ],
    ids=[
        "empty-command-id",
        "path-command-id",
        "long-idempotency-key",
        "zero-generation",
        "boolean-generation",
        "zero-issue",
        "repository-without-name",
        "repository-with-extra-segment",
        "unknown-stage",
        "uppercase-revision",
        "short-revision",
        "uppercase-workspace",
        "path-workspace",
        "workspace-key-over-bound",
        "short-reference",
        "uppercase-reference",
        "path-reference",
        "short-digest",
        "invalid-plan-digest",
        "branch-double-dot",
        "branch-double-slash",
        "branch-at-brace",
        "branch-backslash",
        "branch-lock-suffix",
        "branch-head",
        "branch-leading-slash",
        "branch-dot-component",
        "branch-dot-component-with-slash",
        "branch-leading-dot-component",
        "branch-lock-component-mid-path",
    ],
)
def test_command_rejects_bad_field(field: str, value: object, match: str) -> None:
    """Each bad field raises its named error."""
    with pytest.raises(ValueError, match=match):
        validate_command(command(**{field: value}))


def test_command_rejects_unknown_field() -> None:
    """An extra field is an error, not an ignored value."""
    with pytest.raises(ValueError, match="missing or unknown fields"):
        validate_command(command(model="some-model"))


def test_command_rejects_missing_field() -> None:
    """A missing field is an error, not a default."""
    value = command()
    del value["promptRef"]
    with pytest.raises(ValueError, match="missing or unknown fields"):
        validate_command(value)


@pytest.mark.parametrize(
    ("budgets", "match"),
    [
        ({"deadlineSeconds": 0, "testTimeoutSeconds": 1, "maxTurns": 1}, "invalid stage integer"),
        (
            {"deadlineSeconds": 86_401, "testTimeoutSeconds": 1, "maxTurns": 1},
            "invalid stage integer",
        ),
        ({"deadlineSeconds": 1, "testTimeoutSeconds": 1}, "missing or unknown fields"),
        (
            {"deadlineSeconds": 1, "testTimeoutSeconds": 1, "maxTurns": 1, "extra": 1},
            "missing or unknown fields",
        ),
    ],
    ids=["zero-deadline", "oversize-deadline", "missing-turn-budget", "unknown-budget"],
)
def test_command_rejects_bad_budgets(budgets: object, match: str) -> None:
    """The budget object is closed and bounded."""
    with pytest.raises(ValueError, match=match):
        validate_command(command(budgets=budgets))


@pytest.mark.parametrize(
    ("assignment", "match"),
    [
        (
            {
                "workerId": "worker-a",
                "poolId": "pool-a",
                "host": "worker-host",
                "allocationId": None,
                "generation": 2,
            },
            "stage assignment generation differs from the command",
        ),
        (
            {
                "workerId": "worker-a",
                "poolId": "pool-a",
                "host": "worker-host",
                "generation": 1,
            },
            "missing or unknown fields",
        ),
        (
            {
                "workerId": "worker-a",
                "poolId": "pool-a",
                "host": "worker-host",
                "allocationId": "/run/allocation",
                "generation": 1,
            },
            "invalid stage identifier",
        ),
    ],
    ids=["generation-mismatch", "missing-allocation-field", "path-allocation"],
)
def test_command_rejects_bad_assignment(assignment: object, match: str) -> None:
    """The assignment object is closed and must agree with the command generation."""
    with pytest.raises(ValueError, match=match):
        validate_command(command(assignment=assignment))


def test_command_allows_absent_allocation() -> None:
    """An unscheduled host carries an explicit null allocation."""
    value = command(
        assignment={
            "workerId": "worker-a",
            "poolId": "pool-a",
            "host": "worker-host",
            "allocationId": None,
            "generation": 1,
        }
    )
    assert validate_command(value)["assignment"]["allocationId"] is None


def test_command_requires_branch_for_implementation() -> None:
    """An implementation stage without a branch raises its named error."""
    with pytest.raises(ValueError, match="requires a branch"):
        validate_command(command(branch=None))


def test_command_rejects_wrong_schema() -> None:
    """A different schema string raises its named error."""
    with pytest.raises(ValueError, match="unsupported stage command schema"):
        validate_command(command(schema="hi/fleet/stage/v2"))


def test_decode_rejects_duplicate_key() -> None:
    """A duplicate JSON key raises its named error."""
    with pytest.raises(ValueError, match="duplicate key"):
        decode_object(b'{"generation":1,"generation":1}')


def test_decode_rejects_non_object() -> None:
    """A JSON array is not a stage object."""
    with pytest.raises(ValueError, match="not an object"):
        decode_object(b"[]")


def test_decode_rejects_deep_nesting() -> None:
    """Excessive nesting raises its named error."""
    data = b'{"a":' * 20 + b"1" + b"}" * 20
    with pytest.raises(ValueError, match="too deep"):
        decode_object(data)


def test_result_round_trip_is_stable_across_key_order() -> None:
    """The canonical digest does not change with key order."""
    value = result(command())
    reordered = {name: value[name] for name in reversed(list(value))}
    assert digest({k: v for k, v in reordered.items() if k != "sha256"}) == value["sha256"]
    assert validate_result(reordered) == value


def test_result_rejects_wrong_digest() -> None:
    """A digest that does not cover the fields raises its named error."""
    value = result(command())
    value["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="digest does not match"):
        validate_result(value)


def test_result_rejects_tampered_field() -> None:
    """A changed field with the old digest raises its named error."""
    value = result(command())
    value["headRevision"] = "c" * 40
    with pytest.raises(ValueError, match="digest does not match"):
        validate_result(value)


def test_result_rejects_unknown_field() -> None:
    """An extra result field is an error."""
    value = result(command())
    value["extra"] = 1
    with pytest.raises(ValueError, match="missing or unknown fields"):
        validate_result(value)


def test_result_rejects_missing_field() -> None:
    """A missing result field is an error, not a default."""
    value = result(command())
    del value["reasonCode"]
    value["sha256"] = digest(value)
    with pytest.raises(ValueError, match="missing or unknown fields"):
        validate_result(value)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"outcome": "unknown"}, "invalid stage outcome"),
        ({"outcome": "completed", "pullRequest": None}, "requires a revision, branch"),
        ({"outcome": "completed", "branch": None}, "requires a revision, branch"),
        ({"outcome": "completed", "headRevision": None}, "requires a revision, branch"),
        ({"outcome": "failed", "reasonCode": None}, "requires a reason code"),
        (
            {"pullRequest": {"number": 1, "url": "https://github.com/owner/name/pull/2"}},
            "invalid stage pull request",
        ),
        (
            {"pullRequest": {"number": 1, "url": "http://github.com/owner/name/pull/1"}},
            "invalid stage pull request",
        ),
        ({"changedPaths": ["/abs/path.py"]}, "invalid stage changed path"),
        ({"changedPaths": ["../escape.py"]}, "invalid stage changed path"),
        ({"changedPaths": [""]}, "invalid stage changed path"),
        ({"changedPaths": "a.py"}, "invalid stage changed paths"),
        ({"tests": {"commandDigest": "e" * 64}}, "missing or unknown fields"),
        (
            {
                "tests": {
                    "commandDigest": "e" * 64,
                    "exitCode": 256,
                    "durationSeconds": 1,
                    "summaryDigest": "f" * 64,
                }
            },
            "invalid stage integer",
        ),
        ({"message": "x" * (64 * 1024 + 1)}, "invalid stage text"),
        ({"message": "first\nsecond\x01third"}, "invalid stage text"),
        ({"branch": "HEAD"}, "invalid stage branch"),
        ({"resultRef": "not-a-ref"}, "invalid stage reference"),
        ({"reasonCode": "has space"}, "invalid stage identifier"),
    ],
    ids=[
        "unknown-outcome",
        "completed-without-pull-request",
        "completed-without-branch",
        "completed-without-revision",
        "failed-without-reason",
        "pull-url-number-mismatch",
        "pull-url-not-https",
        "absolute-changed-path",
        "traversal-changed-path",
        "empty-changed-path",
        "changed-paths-not-list",
        "tests-missing-field",
        "tests-exit-code-out-of-range",
        "oversize-message",
        "control-char-message",
        "branch-head",
        "bad-result-reference",
        "bad-reason-code",
    ],
)
def test_result_rejects_bad_document(overrides: dict[str, object], match: str) -> None:
    """Each bad result raises its named error."""
    with pytest.raises(ValueError, match=match):
        validate_result(result(command(), **overrides))


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("commandId", "command-0002", "command differs"),
        ("generation", 2, "generation differs"),
        ("stage", "pr_review", "stage differs"),
        ("workspaceKey", "workspace-other", "workspace differs"),
        ("baseRevision", "c" * 40, "base revision differs"),
    ],
    ids=["command-id", "generation", "stage", "workspace", "base-revision"],
)
def test_bind_rejects_mismatched_result(field: str, value: object, match: str) -> None:
    """A result that does not agree with the command raises its named error."""
    admitted = validate_command(command())
    overrides = {field: value}
    if field == "stage":
        overrides["resultRef"] = "1" * 32
    with pytest.raises(ValueError, match=match):
        bind_result(admitted, result(command(), **overrides))


def test_bind_accepts_matching_result() -> None:
    """A result that agrees with the command is returned unchanged."""
    admitted = validate_command(command())
    value = result(command())
    assert bind_result(admitted, value) == value


def test_stage_and_result_stage_names_agree() -> None:
    """Each stage name is accepted by both validators."""
    for stage, branch in (("planning", None), ("implementation", "b"), ("pr_review", None)):
        admitted = validate_command(command(stage=stage, branch=branch))
        outcome = "completed" if stage == "implementation" else "blocked"
        value = result(
            command(stage=stage, branch=branch),
            outcome=outcome,
            reasonCode=None if outcome == "completed" else "recorded",
            headRevision=None if stage != "implementation" else _HEAD,
            branch=None if stage != "implementation" else branch,
        )
        if stage == "implementation":
            value["pullRequest"] = {"number": 1, "url": "https://github.com/owner/name/pull/1"}
            value["sha256"] = digest({k: v for k, v in value.items() if k != "sha256"})
        assert bind_result(admitted, value)["stage"] == stage


def test_json_encoding_has_no_whitespace_or_newline() -> None:
    """The canonical form is compact and newline-free."""
    data = encoded(command())
    assert b" " not in data
    assert not data.endswith(b"\n")
    assert json.loads(data) == command()


def test_result_message_permits_newlines() -> None:
    """A multi-line message round-trips, matching the issue contract."""
    value = result(command(), message="line one\nline two\twith tab\r\n")
    admitted = validate_result(value)
    assert admitted["message"] == "line one\nline two\twith tab\r\n"


@pytest.mark.parametrize("stage", ["planning", "pr_review"])
def test_non_publication_stage_completes_with_private_result_reference(stage: str) -> None:
    """Planning and review complete through a referenced body, not a pull request."""
    stage_command = command(stage=stage, branch=None)
    value = result(
        stage_command,
        headRevision=None,
        branch=None,
        pullRequest=None,
        changedPaths=[],
        tests=None,
        resultRef="1" * 32,
    )

    assert bind_result(validate_command(stage_command), value)["resultRef"] == "1" * 32


@pytest.mark.parametrize("stage", ["planning", "pr_review"])
def test_completed_non_publication_stage_requires_result_reference(stage: str) -> None:
    """A completed planning or review result cannot discard its only output."""
    value = result(
        command(stage=stage, branch=None),
        headRevision=None,
        branch=None,
        pullRequest=None,
        changedPaths=[],
        tests=None,
        resultRef=None,
    )

    with pytest.raises(ValueError, match="completed planning or pr_review result requires"):
        validate_result(value)


def test_command_workspace_key_at_bound_is_accepted() -> None:
    """The workspace key bound admits exactly 128 characters."""
    assert validate_command(command(workspaceKey="w" * 128))["workspaceKey"] == "w" * 128


def test_worst_case_command_is_bounded_and_valid() -> None:
    """Every field at its maximum width validates within the published bound."""
    value = command(
        commandId="C" * 128,
        idempotencyKey="I" * 128,
        generation=2**63 - 1,
        repository="O" * 100 + "/" + "N" * 100,
        issue=2**63 - 1,
        branch="b" * 200,
        workspaceKey="w" * 128,
        budgets={"deadlineSeconds": 86_400, "testTimeoutSeconds": 86_400, "maxTurns": 1024},
        assignment={
            "workerId": "W" * 128,
            "poolId": "P" * 128,
            "host": "h" * 1024,
            "allocationId": "A" * 128,
            "generation": 2**63 - 1,
        },
    )
    assert validate_command(value) == value
    assert len(encoded(value)) == 2838
