"""Pin the legacy fleet job wire records without changing their implementation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, cast

import pytest

from hephaestus.fleet.job_results import (
    MAX_ANSWER_BYTES,
    MAX_RECORD_BYTES,
    digest,
    encoded,
    owner_identity,
    validate_request,
)

FIXTURE = Path(__file__).parents[2] / "fixtures" / "fleet" / "job_results_v1.golden.json"


def golden() -> dict[str, Any]:
    """Load the reviewed legacy wire examples."""
    return cast(dict[str, Any], json.loads(FIXTURE.read_text(encoding="utf-8")))


@pytest.mark.parametrize("name", ["selector", "association", "owner", "terminal"])
def test_legacy_wire_records_match_golden_bytes_and_digests(name: str) -> None:
    """Canonical bytes and complete-record digests remain stable."""
    entry = golden()["records"][name]
    value = entry["value"]

    assert set(value) == set(entry["fields"])
    assert encoded(value).decode("utf-8") == entry["encoded"]
    assert digest(value) == entry["sha256"]
    assert hashlib.sha256(entry["encoded"].encode("utf-8")).hexdigest() == entry["sha256"]


def test_golden_selector_and_association_keep_their_closed_contracts() -> None:
    """The existing request validator accepts exactly the pinned variants."""
    records = golden()["records"]

    validate_request(records["selector"]["value"], "job-result")
    validate_request(records["association"]["value"], "associate-job")
    with pytest.raises(ValueError, match="invalid_job_request"):
        validate_request(
            {**records["selector"]["value"], "unexpected": "not-in-v1"},
            "job-result",
        )


def test_golden_owner_identity_excludes_uncontracted_session_state() -> None:
    """Only the pinned owner fields cross the legacy result boundary."""
    owner = golden()["records"]["owner"]["value"]

    assert owner_identity({**owner, "providerSecret": "not-in-v1"}) == owner


def test_golden_terminal_digest_binds_the_unsigned_terminal_result() -> None:
    """The terminal result's own digest covers every field except itself."""
    terminal = golden()["records"]["terminal"]["value"]
    unsigned = {key: value for key, value in terminal.items() if key != "sha256"}

    assert terminal["schema"] == "hi/fleet/job-result/v1"
    assert terminal["sha256"] == digest(unsigned)


def test_golden_byte_limits_are_unchanged() -> None:
    """The legacy answer and journal-record caps remain byte-compatible."""
    limits = golden()["limits"]

    assert MAX_ANSWER_BYTES == limits["answerBytes"] == 64 * 1024
    assert MAX_RECORD_BYTES == limits["recordBytes"] == 768 * 1024
