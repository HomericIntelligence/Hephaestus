"""Check recorded two-host fleet evidence without claiming a live deployment.

Run explicitly with ``FLEET_CROSS_NODE_CANARY=1`` and
``FLEET_CROSS_NODE_CANARY_CONFIG=<descriptor-path>`` plus
``--override-ini="addopts=" --no-cov``. The operator writes the descriptor from
fleet-management records and GitHub. This test checks recorded-fact consistency;
it does not open a socket, discover a worker, or prove a live two-host route.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.integration

_SCHEMA = "hi/fleet/cross-node-canary/v1"
_RESULT_SCHEMA = "hi/fleet/cross-node-canary-result/v1"
_RESULT_PATH = Path(__file__).resolve().parents[3] / "build" / "cross-node-canary" / "results.json"

_EXPECTED = {
    1: "Host A has no workspace directory for the issue",
    2: "Host A sends only fleet commands and private objects, with no worktree",
    3: "The worker record identifies Host B",
    4: "The worker record has a non-empty allocation identifier",
    5: "The effective transport address is not loopback",
    6: "The pull request matches the recorded revisions and closing line",
    7: "The control node reviews without a Host A workspace",
    8: "A worker restart reconciles without a duplicate turn or pull request",
    9: "A control restart reattaches the same command identifier",
    10: "Generation and lease checks reject a second worker",
}

_CHECKS = {
    1: ("1_host_a_no_workspace", ["verified", "note"]),
    2: ("2_host_a_egress", ["observed", "worktree_operations"]),
    3: ("3_worker_identity", ["hostId"]),
    4: ("4_allocation_id", ["allocationId"]),
    5: ("5_transport", ["address"]),
    6: (
        "6_pull_request",
        [
            "exists",
            "url",
            "head_sha",
            "base_sha",
            "body_has_closes_line",
            "changed_paths",
            "result_changed_paths",
            "signature_verified",
            "push_authenticated",
            "credential_scope",
        ],
    ),
    7: (
        "7_control_node_pr_review",
        [
            "ran",
            "workspace_on_host_a",
            "reviewed_head_sha",
            "fresh_pr_head_sha",
            "pr_diff_nonempty",
            "write_denied",
        ],
    ),
    8: (
        "8_kill_mid_turn",
        [
            "hold",
            "duplicate_pr_count",
            "restart_read_record",
            "restart_reran_turn",
            "recovered_publication_states",
        ],
    ),
    9: ("9_restart_reattach", ["command_id_before_kill", "command_id_after_restart"]),
    10: ("10_duplicate_worker", ["rejected", "generation_rejection", "lease_rejection"]),
}


def _required_text(container: dict[str, Any], key: str) -> str:
    value = container.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _load_descriptor() -> dict[str, Any]:
    if os.environ.get("FLEET_CROSS_NODE_CANARY") != "1":
        pytest.skip("Set FLEET_CROSS_NODE_CANARY=1 for two-host recorded-fact probes")
    configured = os.environ.get("FLEET_CROSS_NODE_CANARY_CONFIG")
    if not configured:
        pytest.fail("FLEET_CROSS_NODE_CANARY_CONFIG must name a readable JSON descriptor")
    try:
        descriptor = json.loads(Path(configured).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        pytest.fail(f"Cannot read the cross-node descriptor: {error}")
    if not isinstance(descriptor, dict):
        pytest.fail("The cross-node descriptor must be a JSON object")
    try:
        if descriptor.get("schema") != _SCHEMA:
            raise ValueError(f"schema must equal {_SCHEMA}")
        hosts = descriptor.get("hosts")
        if not isinstance(hosts, dict):
            raise ValueError("hosts must be an object")
        host_a = _required_text(hosts, "a")
        host_b = _required_text(hosts, "b")
        if descriptor.get("issue") != 3857:
            raise ValueError("issue must equal 3857")
        datetime.fromisoformat(_required_text(descriptor, "recorded_at"))
        _required_text(descriptor, "recorder")
        sources = descriptor.get("sources")
        if not isinstance(sources, dict):
            raise ValueError("sources must be an object")
        _required_text(sources, "fleet_management")
        _required_text(sources, "github")
    except (ValueError, TypeError) as error:
        pytest.fail(f"Invalid cross-node descriptor: {error}")
    if host_a == host_b:
        pytest.skip("Single-host run -- Hosts A and B must differ")
    return descriptor


@pytest.fixture
def cross_node_descriptor() -> dict[str, Any]:
    """Load a loud-on-error operator descriptor, or skip an unconfigured run."""
    return _load_descriptor()


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _not_loopback(value: Any) -> bool:
    if not _nonempty(value):
        return False
    address = value.strip()
    parsed = urlsplit(address if "://" in address else f"//{address}")
    try:
        host = parsed.hostname
    except ValueError:
        return False
    if not host:
        return False
    if host.rstrip(".").lower() == "localhost":
        return False
    try:
        return not ip_address(host).is_loopback
    except ValueError:
        return True


def _pull_request_url(value: Any) -> bool:
    if not _nonempty(value):
        return False
    parsed = urlsplit(value.strip())
    parts = parsed.path.strip("/").split("/")
    return (
        parsed.scheme == "https"
        and parsed.netloc == "github.com"
        and not parsed.query
        and not parsed.fragment
        and len(parts) == 4
        and all(parts[:2])
        and parts[2] == "pull"
        and parts[3].isdigit()
        and int(parts[3]) > 0
    )


def _revision(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value) is not None


def _paths(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            _nonempty(path)
            and not path.startswith("/")
            and "\\" not in path
            and all(part not in {"", ".", ".."} for part in path.split("/"))
            for path in value
        )
    )


def _passes(number: int, fact: dict[str, Any], host_b: str) -> bool:
    if number == 1:
        return fact.get("verified") is True and _nonempty(fact.get("note"))
    if number == 2:
        return isinstance(fact.get("observed"), list) and fact.get("worktree_operations") == 0
    if number == 3:
        return fact.get("hostId") == host_b
    if number == 4:
        return _nonempty(fact.get("allocationId"))
    if number == 5:
        return _not_loopback(fact.get("address"))
    if number == 6:
        return (
            fact.get("exists") is True
            and _pull_request_url(fact.get("url"))
            and _revision(fact.get("head_sha"))
            and _revision(fact.get("base_sha"))
            and fact.get("body_has_closes_line") is True
            and _paths(fact.get("changed_paths"))
            and fact.get("changed_paths") == fact.get("result_changed_paths")
            and fact.get("signature_verified") is True
            and fact.get("push_authenticated") is True
            and fact.get("credential_scope") == "repository"
        )
    if number == 7:
        return (
            fact.get("ran") is True
            and fact.get("workspace_on_host_a") is False
            and _revision(fact.get("reviewed_head_sha"))
            and fact.get("reviewed_head_sha") == fact.get("fresh_pr_head_sha")
            and fact.get("pr_diff_nonempty") is True
            and fact.get("write_denied") is True
        )
    if number == 8:
        return (
            fact.get("hold") == "reconciliation_required"
            and fact.get("duplicate_pr_count") == 0
            and fact.get("restart_read_record") is True
            and fact.get("restart_reran_turn") is False
            and isinstance(fact.get("recovered_publication_states"), list)
            and {"committed", "pushed", "published"}.issubset(fact["recovered_publication_states"])
        )
    if number == 9:
        before = fact.get("command_id_before_kill")
        after = fact.get("command_id_after_restart")
        return _nonempty(before) and before == after
    return (
        fact.get("rejected") is True
        and _nonempty(fact.get("generation_rejection"))
        and _nonempty(fact.get("lease_rejection"))
    )


def _result_entry(
    number: int,
    assertions: dict[str, Any],
    host_b: str,
    predicate: Callable[[int, dict[str, Any], str], bool],
) -> dict[str, Any]:
    name, fields = _CHECKS[number]
    checked = [f'assertions["{name}"].{field}' for field in fields]
    value = assertions.get(name)
    fact = value if isinstance(value, dict) else {}
    passed = predicate(number, fact, host_b)
    return {
        "id": number,
        "expected": _EXPECTED[number],
        "observed": fact,
        "status": "pass" if passed else "FAIL",
        "checked": checked,
    }


def _result_document(descriptor: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:
    overall = "pass" if all(entry["status"] == "pass" for entry in entries) else "FAIL"
    return {
        "schema": _RESULT_SCHEMA,
        "descriptor": {
            "hosts": descriptor["hosts"],
            "issue": descriptor["issue"],
            "recorded_at": descriptor["recorded_at"],
            "recorder": descriptor["recorder"],
            "sources": descriptor["sources"],
        },
        "assertions": entries,
        "overall": overall,
    }


def test_recorded_publication_evidence_requires_identity_and_scope() -> None:
    """Reject synthetic PR records without publication and path evidence."""
    fact = {
        "exists": True,
        "url": "https://github.com/HomericIntelligence/Hephaestus/pull/3851",
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
        "body_has_closes_line": True,
        "changed_paths": ["hephaestus/fleet/worker.py"],
        "result_changed_paths": ["hephaestus/fleet/worker.py"],
        "signature_verified": True,
        "push_authenticated": True,
        "credential_scope": "repository",
    }
    assert _passes(6, fact, "worker-b")
    for field, value in (
        ("url", "https://example.invalid/pull/3851"),
        ("head_sha", "RECORDED_HEAD"),
        ("result_changed_paths", ["hephaestus/fleet/unrecorded.py"]),
        ("signature_verified", False),
        ("push_authenticated", False),
        ("credential_scope", "host"),
    ):
        assert not _passes(6, {**fact, field: value}, "worker-b")


def test_recorded_review_evidence_requires_fresh_head_and_write_denial() -> None:
    """Reject a review record that lacks exact-head containment evidence."""
    fact = {
        "ran": True,
        "workspace_on_host_a": False,
        "reviewed_head_sha": "c" * 40,
        "fresh_pr_head_sha": "c" * 40,
        "pr_diff_nonempty": True,
        "write_denied": True,
    }
    assert _passes(7, fact, "worker-b")
    assert not _passes(7, {**fact, "fresh_pr_head_sha": "d" * 40}, "worker-b")
    assert not _passes(7, {**fact, "pr_diff_nonempty": False}, "worker-b")
    assert not _passes(7, {**fact, "write_denied": False}, "worker-b")


def test_recorded_recovery_requires_all_publication_states() -> None:
    """Reject crash evidence that skips a durable publication state."""
    fact = {
        "hold": "reconciliation_required",
        "duplicate_pr_count": 0,
        "restart_read_record": True,
        "restart_reran_turn": False,
        "recovered_publication_states": ["committed", "pushed", "published"],
    }
    assert _passes(8, fact, "worker-b")
    assert not _passes(
        8,
        {**fact, "recovered_publication_states": ["committed", "published"]},
        "worker-b",
    )


def test_result_document_retains_source_locators() -> None:
    """Retain operator evidence locators in the mechanics-only artifact."""
    sources = {"fleet_management": "fleet record locator", "github": "PR API locator"}
    descriptor = {
        "hosts": {"a": "control-a", "b": "worker-b"},
        "issue": 3857,
        "recorded_at": "2026-12-10T00:00:00+00:00",
        "recorder": "operator",
        "sources": sources,
    }
    assert _result_document(descriptor, [])["descriptor"]["sources"] == sources


def test_cross_node_route_two_hosts_recorded_facts(cross_node_descriptor: dict[str, Any]) -> None:
    """Record each ordered result before reporting any failed assertion."""
    descriptor = cross_node_descriptor
    assertions = descriptor.get("assertions")
    assertions = assertions if isinstance(assertions, dict) else {}
    entries = [
        _result_entry(number, assertions, descriptor["hosts"]["b"], _passes)
        for number in range(1, 11)
    ]
    result = _result_document(descriptor, entries)
    _RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    _RESULT_PATH.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert result["overall"] == "pass", f"Recorded cross-node failures in {_RESULT_PATH}"
