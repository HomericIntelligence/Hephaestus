"""Private per-repository review-coverage journal.

The journal stores one atomic JSON record per repository and pull request
below the coordinator private state root. It is a strict adapter: a missing,
duplicate, corrupt, unsupported-schema, wrong-repository, or wrong-PR record
returns no usable coverage, so the caller selects ``full``.

The journal holds coverage metadata and structured change records only. It
holds no review body, prompt, patch text, or secret.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from hephaestus.automation.review_contracts import (
    ReviewContractError,
    ReviewCoverageRecord,
)
from hephaestus.io.utils import write_secure

_JOURNAL_DIR = "review-coverage"


class ReviewCoverageJournal:
    """Persist strict coverage records below one private state root."""

    def __init__(self, root: Path | str) -> None:
        """Use ``root`` as the private coordinator state root."""
        self._root = Path(root)

    def path_for(self, *, org: str, repo: str, pr_number: int) -> Path:
        """Return the record path for one repository pull request."""
        if not org or not repo or "/" in org or "/" in repo:
            raise ValueError("the coverage journal requires a plain org and repository")
        if type(pr_number) is not int or pr_number < 1:
            raise ValueError("the coverage journal requires a positive pull-request number")
        return self._root / org / repo / _JOURNAL_DIR / f"pr-{pr_number}.json"

    def read(self, *, org: str, repo: str, pr_number: int) -> ReviewCoverageRecord | None:
        """Return the record when it is usable, otherwise None.

        A missing, unreadable, corrupt, or incompatible record returns None.
        The caller treats None as no coverage and selects ``full``.
        """
        path = self.path_for(org=org, repo=repo, pr_number=pr_number)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        try:
            record = ReviewCoverageRecord.from_dict(cast(dict[str, object], raw))
        except (ReviewContractError, TypeError, ValueError):
            return None
        if record.repository != f"{org}/{repo}":
            return None
        if record.pr_number != pr_number:
            return None
        return record

    def write(self, record: ReviewCoverageRecord) -> Path:
        """Write one record with an atomic replacement.

        The write goes to a temporary file in the same directory and replaces
        the target only after the complete content is on disk.
        """
        if not isinstance(record, ReviewCoverageRecord):
            raise TypeError("the coverage journal requires a coverage record")
        org, _, repo = record.repository.partition("/")
        path = self.path_for(org=org, repo=repo, pr_number=record.pr_number)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"))
        write_secure(path, payload + "\n")
        return path

    def clear(self, *, org: str, repo: str, pr_number: int) -> bool:
        """Remove one record and report whether a file was removed."""
        path = self.path_for(org=org, repo=repo, pr_number=pr_number)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True
