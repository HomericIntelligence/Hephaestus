"""Control-only executor for one worker-owned stage command.

The Fleet route splits one stage into a control node and a worker node
(ADR-0078). The control node keeps intent, admission, verification, review
and merge admission. The worker owns the workspace and the contained turn.
This module is the control-side boundary. It:

- builds the ``hi/fleet/stage/v1`` command from a :class:`StagePlacement`
  and a private prompt reference,
- publishes the private prompt body by reference through an injected async
  :class:`StageChannel` (the NATS durable-stream channel is owned by another
  agent; this module never opens a local worker socket),
- dispatches one ``run-stage`` command through the injected controller and
  reads the terminal receipt back,
- verifies the private result body and the ``hi/fleet/stage-result/v1``
  document (including the result digest), and never publishes bodies,
- never resends an immutable command ID: every receipt is read before any
  submit and every submit is guarded by command identity.

The worker receives only a scoped repository publication credential. Control
retains GitHub verification, review verdicts, and merge admission. GitHub and
Keystone records carry references and digests, never prompt, plan, findings,
or result bodies. Bodies travel only through the private channel.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast, runtime_checkable

from hephaestus.fleet import stage_contract
from hephaestus.nats.stage_channel import MAX_OBJECT_BYTES

from .stage_base import monotonic

_MAX_BODY_BYTES = MAX_OBJECT_BYTES

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_WORKSPACE_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
_REVISION_RE = re.compile(r"[a-f0-9]{40}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_REFERENCE_RE = re.compile(r"[a-f0-9]{32}")
_HOST_TEXT_MAX = 1024
_GENERATION_MAX = 2**63 - 1

_BUDGET_NAMES = ("deadlineSeconds", "testTimeoutSeconds", "maxTurns")


def _has_closes_line(body: object, issue: int) -> bool:
    """Require an exact ``Closes #<issue>`` line, not a substring match."""
    if not isinstance(body, str):
        return False
    expected = f"Closes #{issue}"
    return any(line.strip().lower() == expected.lower() for line in body.splitlines())


class StageProtocolError(ValueError):
    """Reject an unconfirmed boundary without retrying the command."""


class StageReceiptMissingError(Exception):
    """Raised by the controller when a command has no recorded receipt."""


@dataclass(frozen=True)
class StagePlacement:
    """One worker-node placement for a stage command.

    A placement is identity, not execution authority. It never carries a
    body, a path, or a lease. ``allocation_id`` is optional: Agamemnon may
    report an allocation identifier or none.
    """

    worker_id: str
    pool_id: str
    host: str
    allocation_id: str | None
    generation: int
    workspace_key: str
    base_revision: str

    def __post_init__(self) -> None:
        """Require bounded opaque placement identity values."""
        if not isinstance(self.worker_id, str) or _IDENTIFIER_RE.fullmatch(self.worker_id) is None:
            raise StageProtocolError("stage_placement_worker_id_invalid")
        if not isinstance(self.pool_id, str) or _IDENTIFIER_RE.fullmatch(self.pool_id) is None:
            raise StageProtocolError("stage_placement_pool_id_invalid")
        if (
            not isinstance(self.host, str)
            or not self.host.strip()
            or len(self.host) > _HOST_TEXT_MAX
        ):
            raise StageProtocolError("stage_placement_host_invalid")
        if self.allocation_id is not None and (
            not isinstance(self.allocation_id, str)
            or _IDENTIFIER_RE.fullmatch(self.allocation_id) is None
        ):
            raise StageProtocolError("stage_placement_allocation_id_invalid")
        if type(self.generation) is not int or not 1 <= self.generation <= _GENERATION_MAX:
            raise StageProtocolError("stage_placement_generation_invalid")
        if (
            not isinstance(self.workspace_key, str)
            or _WORKSPACE_KEY_RE.fullmatch(self.workspace_key) is None
        ):
            raise StageProtocolError("stage_placement_workspace_key_invalid")
        if (
            not isinstance(self.base_revision, str)
            or _REVISION_RE.fullmatch(self.base_revision) is None
        ):
            raise StageProtocolError("stage_placement_base_revision_invalid")

    def assignment_dict(self) -> dict[str, Any]:
        """Return the contract assignment object for this placement."""
        return {
            "workerId": self.worker_id,
            "poolId": self.pool_id,
            "host": self.host,
            "allocationId": self.allocation_id,
            "generation": self.generation,
        }

    def to_dict(self) -> dict[str, Any]:
        """Return the camelCase wire form of this placement."""
        return {
            "workerId": self.worker_id,
            "poolId": self.pool_id,
            "host": self.host,
            "allocationId": self.allocation_id,
            "generation": self.generation,
            "workspaceKey": self.workspace_key,
            "baseRevision": self.base_revision,
        }


@dataclass(frozen=True)
class VerifiedStageResult:
    """One verified terminal stage result.

    ``body`` is the private result body when the command accepted one
    (planning artifacts; pr_review findings). The result document's
    ``sha256`` has already been checked against its fields before this
    value is returned.
    """

    command_id: str
    stage: str
    outcome: str
    result: Mapping[str, Any]
    body: bytes | None


@runtime_checkable
class FleetManagementClient(Protocol):
    """The legacy caller-owned fleet-management client.

    Mirrors the ``FleetController`` protocol in fleet_execution: the caller
    owns the transport (Agamemnon/Keystone) and the exact wire shape. The
    controller never opens a local worker socket.
    """

    async def fleet_command(
        self, kind: str, resource_id: str, operation: str, body: dict[str, Any]
    ) -> Mapping[str, Any]:
        """Submit one control command through the canonical controller."""

    async def fleet_get(self, kind: str, resource_id: str) -> Mapping[str, Any] | None:
        """Read an existing controller resource, or ``None`` when absent."""


class FleetStageController:
    """Concrete run-stage controller over the fleet-management client.

    Submits the run-stage through fleet management (never a local
    associate-job socket), reads the terminal receipt back, and validates
    the placement against the controller record. One command ID is one
    immutable intent: callers read the receipt before any submit.
    """

    def __init__(
        self,
        client: FleetManagementClient,
        *,
        target_kind: str = "workers",
        commands_kind: str = "commands",
    ) -> None:
        """Keep the caller-owned client and bounded target identities."""
        if not isinstance(client, FleetManagementClient):
            raise StageProtocolError("stage_controller_invalid")
        self._client = client
        self._target_kind = target_kind
        self._commands_kind = commands_kind

    async def submit_stage(
        self,
        command: Mapping[str, Any],
        *,
        tests_command: str | None = None,
        target_id: str | None = None,
        reservation_paths: Sequence[str] = (),
        pull_request: Mapping[str, Any] | None = None,
        intent_digest: str | None = None,
    ) -> Mapping[str, Any]:
        """Submit one immutable run-stage command; never resend it.

        The body is the exact private message the worker's dispatcher parses:
        a canonical ``hi/fleet/stage/v1`` command nested under ``command``.
        No stage payload, identity, or budgets are flattened into a separate
        ``payload`` object. The prompt body travels by reference and the
        worker reads it through the private channel — never inline. The
        configured tests command (implementation stage) rides as a
        nonblank sibling, never inside the contract command. A contained
        worker resolves an admitted session through the ``targetId`` leg of
        the same message.
        """
        command_id = command.get("commandId")
        if not isinstance(command_id, str) or _IDENTIFIER_RE.fullmatch(command_id) is None:
            raise StageProtocolError("stage_command_invalid")
        assignment = command.get("assignment")
        if not isinstance(assignment, Mapping):
            raise StageProtocolError("stage_placement_assignment_invalid")
        worker_id = assignment.get("workerId")
        if not isinstance(worker_id, str) or not worker_id:
            raise StageProtocolError("stage_placement_worker_id_invalid")
        if isinstance(tests_command, str) and not tests_command.strip():
            tests_command = None
        if isinstance(target_id, str) and not target_id.strip():
            target_id = None
        canonical_command = stage_contract.validate_command(dict(command))
        envelope_digest = stage_contract.envelope_digest(
            canonical_command,
            tests_command=tests_command,
            target_id=target_id,
            reservation_paths=reservation_paths,
            pull_request=pull_request,
        )
        if intent_digest is not None and intent_digest != envelope_digest:
            raise StageProtocolError("stage_intent_mismatch")
        body = {
            "operation": "run-stage",
            "command": canonical_command,
            "intentDigest": envelope_digest,
            "reservationPaths": list(reservation_paths),
            "pullRequest": dict(pull_request) if pull_request is not None else None,
        }
        if isinstance(tests_command, str) and tests_command.strip():
            body["testsCommand"] = tests_command
        if isinstance(target_id, str) and target_id.strip():
            body["targetId"] = target_id
        response = await self._client.fleet_command(self._target_kind, worker_id, "run-stage", body)
        return self._normalize_receipt(response, command_id=command_id)

    async def read_stage(self, command_id: str) -> Mapping[str, Any]:
        """Read the recorded receipt for one immutable command ID."""
        if not isinstance(command_id, str) or _IDENTIFIER_RE.fullmatch(command_id) is None:
            raise StageProtocolError("stage_command_invalid")
        value = await self._client.fleet_get(self._commands_kind, command_id)
        if value is None:
            raise StageReceiptMissingError(command_id)
        return self._normalize_receipt(value, command_id=command_id)

    async def worker_record(self, worker_id: str) -> Mapping[str, Any]:
        """Read one worker record from the controller."""
        value = await self._client.fleet_get("workers", worker_id)
        if not isinstance(value, Mapping):
            raise StageReceiptMissingError(worker_id)
        return value

    async def validate_placement(self, placement: StagePlacement) -> None:
        """Require the placement to agree with the controller record."""
        record = await self.worker_record(placement.worker_id)
        for key, expected in (
            ("workerId", placement.worker_id),
            ("poolId", placement.pool_id),
            ("host", placement.host),
            ("allocationId", placement.allocation_id),
            ("generation", placement.generation),
        ):
            if record.get(key) != expected:
                raise StageProtocolError("stage_placement_record_mismatch")
        if record.get("status") == "draining":
            raise StageProtocolError("stage_placement_draining")

    def _normalize_receipt(self, value: Any, *, command_id: str) -> Mapping[str, Any]:
        """Normalize a worker reply into the shared receipt shape.

        The actual worker replies with the raw ``hi/fleet/stage-result/v1``
        document: outcome, binding fields, and the private evidence reference
        (``resultRef``) live in that document itself. Agamemnon's durable
        command view carries that document under ``stageResult`` with the
        command and current record. In-flight and replay records may carry the
        legacy ``hi/fleet/job/v1`` envelope with an explicit status and a
        ``resultRef``. A receipt that carries a nested ``result`` mapping is
        not a valid terminal shape: the document is the result.
        """
        if not isinstance(value, Mapping):
            raise StageProtocolError("stage_receipt_invalid")
        intent_digest = value.get("intentDigest")
        if not isinstance(intent_digest, str):
            intent_digest = None
        schema = value.get("schema")
        stage_result = value.get("stageResult")
        if (
            schema != stage_contract.RESULT_SCHEMA
            and isinstance(stage_result, Mapping)
            and stage_result.get("schema") == stage_contract.RESULT_SCHEMA
        ):
            value = stage_result
            schema = stage_result.get("schema")
        if schema == stage_contract.RESULT_SCHEMA:
            outcome = value.get("outcome")
            status = _STATUS_BY_OUTCOME.get(str(outcome)) if outcome is not None else None
            if status is None:
                raise StageProtocolError("stage_receipt_invalid")
            result_ref = value.get("resultRef")
            return {
                "schema": "hi/fleet/job-result/v1",
                "commandId": command_id,
                "status": status,
                "result": value,
                "resultRef": result_ref if isinstance(result_ref, str) else None,
                "intentDigest": intent_digest,
            }
        status = value.get("status")
        if not isinstance(status, str) or status not in _KNOWN_STATUSES:
            raise StageProtocolError("stage_receipt_invalid")
        result_ref = value.get("resultRef")
        return {
            "schema": "hi/fleet/job-result/v1",
            "commandId": command_id,
            "status": status,
            "resultRef": result_ref if isinstance(result_ref, str) else None,
            "intentDigest": intent_digest,
        }


_STATUS_BY_OUTCOME = {
    "completed": "completed",
    "failed": "failed",
    "blocked": "blocked",
}
_KNOWN_STATUSES = {"pending", "accepted", "completed", "failed", "blocked"}


@runtime_checkable
class StageChannel(Protocol):
    """Private object channel (owned by another agent).

    Bodies travel only by reference. The control node prepares a reference,
    writes the body under it, and later reads it back. The reference is a
    bounded opaque identifier, never a path or a URL.
    """

    async def prepare(self) -> None:
        """Prepare the private object stream, idempotently."""

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> None:
        """Write one digest-bound body with an idempotent request identity."""

    async def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        """Read one body with full-digest or reference authentication."""


@runtime_checkable
class StageController(Protocol):
    """Fleet-management controller boundary (NATS, never a local socket)."""

    async def submit_stage(
        self,
        command: Mapping[str, Any],
        *,
        tests_command: str | None = None,
        target_id: str | None = None,
        reservation_paths: Sequence[str] = (),
        pull_request: Mapping[str, Any] | None = None,
        intent_digest: str | None = None,
    ) -> Mapping[str, Any]:
        """Submit one run-stage command and return its recorded receipt."""

    async def read_stage(self, command_id: str) -> Mapping[str, Any]:
        """Read the recorded receipt for an immutable command ID."""


class GitHubPublicationReader(Protocol):
    """Narrow GitHub record reader for control-side verification."""

    def branch_head(self, repository: str, branch: str) -> str | None:
        """Return the full head revision of one branch, or None when absent."""

    def pull_request(self, repository: str, number: int) -> Mapping[str, Any] | None:
        """Return the pull request document, or None when absent."""

    def is_ancestor(self, repository: str, ancestor: str, descendant: str) -> bool:
        """Return whether one admitted revision is an ancestor of another."""

    def changed_paths(self, repository: str, number: int) -> Sequence[str]:
        """Return every path changed by the pull request."""


def reference_for_body(prompt_body: bytes) -> str:
    """Return the deterministic reference for one private prompt body."""
    return hashlib.sha256(prompt_body).hexdigest()[:32]


def digest_for_body(prompt_body: bytes) -> str:
    """Return the digest for one private prompt body."""
    return hashlib.sha256(prompt_body).hexdigest()


class StageExecutor:
    """Execute and verify one worker-owned stage command."""

    def __init__(
        self,
        *,
        controller: StageController,
        channel: StageChannel,
        loop: asyncio.AbstractEventLoop,
        monotonic: Callable[[], float] = monotonic,
        poll_interval_s: float = 0.1,
        max_body_bytes: int = _MAX_BODY_BYTES,
        consumer: str = "stage-control",
        target_id: str | None = None,
        tests_command: str | None = None,
        reservation_paths: Sequence[str] = (),
        pull_request: Mapping[str, Any] | None = None,
    ) -> None:
        """Keep the controller, channel, and loop with the supplied values."""
        if not isinstance(controller, StageController):
            raise StageProtocolError("stage_controller_invalid")
        if not isinstance(channel, StageChannel):
            raise StageProtocolError("stage_channel_invalid")
        if not 0 <= poll_interval_s <= 1:
            raise StageProtocolError("stage_poll_interval_invalid")
        if max_body_bytes < 1 or max_body_bytes > _MAX_BODY_BYTES:
            raise StageProtocolError("stage_body_limit_invalid")
        if not isinstance(consumer, str) or _IDENTIFIER_RE.fullmatch(consumer) is None:
            raise StageProtocolError("stage_consumer_invalid")
        if target_id is not None and not isinstance(target_id, str):
            raise StageProtocolError("stage_target_id_invalid")
        if tests_command is not None and not isinstance(tests_command, str):
            raise StageProtocolError("stage_tests_command_invalid")
        self.controller = controller
        self.channel = channel
        self.loop = loop
        self.monotonic = monotonic
        self.poll_interval_s = poll_interval_s
        self.max_body_bytes = max_body_bytes
        self.consumer = consumer
        self.target_id = target_id
        self.tests_command = tests_command
        self.reservation_paths = tuple(reservation_paths)
        self.pull_request = dict(pull_request) if pull_request is not None else None
        self._used = False
        self._used_command_id: str | None = None
        self._used_intent_digest: str | None = None
        self._submitted_intents: dict[str, str] = {}
        self._lock = threading.RLock()

    def fresh(self) -> StageExecutor:
        """Return a fresh executor bound to the same client and channel.

        One executor instance owns one command: after it executes, the next
        stage (e.g. PR review after implementation publication) needs a fresh
        instance reusing the same client, channel, loop, and budgets. A unused
        instance is returned unchanged.
        """
        if not self._used:
            return self
        return StageExecutor(
            controller=self.controller,
            channel=self.channel,
            loop=self.loop,
            monotonic=self.monotonic,
            poll_interval_s=self.poll_interval_s,
            max_body_bytes=self.max_body_bytes,
            consumer=self.consumer,
            target_id=self.target_id,
            tests_command=self.tests_command,
            reservation_paths=self.reservation_paths,
            pull_request=self.pull_request,
        )

    # -- Async plumbing --------------------------------------------------

    def _require_budget(self, deadline_s: float | None, shutdown: threading.Event | None) -> None:
        if shutdown is not None and shutdown.is_set():
            raise StageProtocolError("stage_shutdown_requires_reconciliation")
        if deadline_s is not None and deadline_s - self.monotonic() <= 0:
            raise StageProtocolError("stage_budget_exhausted")

    def _await(
        self, coroutine: Any, deadline_s: float | None, shutdown: threading.Event | None
    ) -> Any:
        """Run one coroutine on the caller-owned loop with a bounded wait."""
        self._require_budget(deadline_s, shutdown)
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            while True:
                timeout = 0.1
                if deadline_s is not None:
                    timeout = min(timeout, max(0.0, deadline_s - self.monotonic()))
                if timeout <= 0:
                    raise StageProtocolError("stage_budget_exhausted")
                try:
                    return future.result(timeout=timeout)
                except TimeoutError:
                    if future.done():
                        raise
        except BaseException:
            future.cancel()
            raise

    # -- Private channel --------------------------------------------------

    def publish_prompt(
        self,
        prompt_body: bytes,
        *,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
    ) -> str:
        """Write the private prompt body and return its reference."""
        if not isinstance(prompt_body, bytes) or not prompt_body:
            raise StageProtocolError("stage_prompt_invalid")
        if len(prompt_body) > self.max_body_bytes:
            raise StageProtocolError("stage_prompt_limit")
        if b"BEGIN_" not in prompt_body:
            raise StageProtocolError("stage_prompt_unfenced")
        reference = reference_for_body(prompt_body)
        digest = digest_for_body(prompt_body)
        self._await(self.channel.prepare(), deadline_s, shutdown)
        self._await(
            self.channel.write(
                reference=reference,
                body=prompt_body,
                sha256=digest,
                request_id=reference,
            ),
            deadline_s,
            shutdown,
        )
        return reference

    def read_body(
        self,
        reference: str,
        *,
        sha256: str | None = None,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
    ) -> bytes:
        """Read and authenticate a private body without exposing it to records."""
        if not isinstance(reference, str) or _REFERENCE_RE.fullmatch(reference) is None:
            raise StageProtocolError("stage_reference_invalid")
        if sha256 is not None and (
            not isinstance(sha256, str) or _DIGEST_RE.fullmatch(sha256) is None
        ):
            raise StageProtocolError("stage_digest_invalid")
        body = self._await(
            self.channel.read(reference=reference, sha256=sha256, consumer=self.consumer),
            deadline_s,
            shutdown,
        )
        if not isinstance(body, bytes) or not body:
            raise StageProtocolError("stage_body_invalid")
        if len(body) > self.max_body_bytes:
            raise StageProtocolError("stage_body_limit")
        actual_digest = digest_for_body(body)
        if sha256 is not None and actual_digest != sha256:
            raise StageProtocolError("stage_body_digest_mismatch")
        if sha256 is None and not actual_digest.startswith(reference):
            raise StageProtocolError("result_body_reference_mismatch")
        return body

    # -- Command construction ---------------------------------------------

    def build_command(
        self,
        *,
        command_id: str,
        idempotency_key: str,
        stage: str,
        repository: str,
        issue: int,
        placement: StagePlacement,
        prompt_reference: str,
        prompt_sha256: str,
        plan_sha256: str | None,
        branch: str | None,
        budgets: Mapping[str, int],
        base_revision: str | None = None,
    ) -> dict[str, Any]:
        """Build the validated ``hi/fleet/stage/v1`` command.

        ``base_revision`` overrides the placement's admitted base; the PR-review
        route uses this to name the exact reviewed PR head while the PR base is
        verified separately through GitHub.
        """
        if not isinstance(placement, StagePlacement):
            raise StageProtocolError("stage_placement_invalid")
        if base_revision is not None and (
            not isinstance(base_revision, str) or _REVISION_RE.fullmatch(base_revision) is None
        ):
            raise StageProtocolError("stage_base_revision_invalid")
        if stage not in stage_contract.STAGES:
            raise StageProtocolError("stage_name_invalid")
        if (
            not isinstance(prompt_reference, str)
            or _REFERENCE_RE.fullmatch(prompt_reference) is None
        ):
            raise StageProtocolError("stage_prompt_reference_invalid")
        if not isinstance(prompt_sha256, str) or _DIGEST_RE.fullmatch(prompt_sha256) is None:
            raise StageProtocolError("stage_prompt_sha256_invalid")
        if plan_sha256 is not None and (
            not isinstance(plan_sha256, str) or _DIGEST_RE.fullmatch(plan_sha256) is None
        ):
            raise StageProtocolError("stage_plan_sha256_invalid")
        if (
            not isinstance(budgets, Mapping)
            or set(budgets) != set(_BUDGET_NAMES)
            or type(budgets["deadlineSeconds"]) is not int
            or type(budgets["testTimeoutSeconds"]) is not int
            or type(budgets["maxTurns"]) is not int
            or not 1 <= budgets["deadlineSeconds"] <= 86_400
            or not 1 <= budgets["testTimeoutSeconds"] <= 86_400
            or not 1 <= budgets["maxTurns"] <= 1024
        ):
            raise StageProtocolError("stage_budgets_invalid")
        command = {
            "schema": stage_contract.STAGE_SCHEMA,
            "commandId": command_id,
            "idempotencyKey": idempotency_key,
            "generation": placement.generation,
            "repository": repository,
            "issue": issue,
            "stage": stage,
            "planSha256": plan_sha256,
            "baseRevision": base_revision if base_revision is not None else placement.base_revision,
            "branch": branch,
            "workspaceKey": placement.workspace_key,
            "promptRef": prompt_reference,
            "promptSha256": prompt_sha256,
            "budgets": {
                "deadlineSeconds": budgets["deadlineSeconds"],
                "testTimeoutSeconds": budgets["testTimeoutSeconds"],
                "maxTurns": budgets["maxTurns"],
            },
            "assignment": placement.assignment_dict(),
        }
        try:
            return stage_contract.validate_command(command)
        except ValueError as exc:
            raise StageProtocolError(f"stage_command_invalid:{exc}") from exc

    # -- Dispatch and terminal receipt -------------------------------------

    def _read_receipt(
        self, command_id: str, *, deadline_s: float | None, shutdown: threading.Event | None
    ) -> Mapping[str, Any] | None:
        self._require_budget(deadline_s, shutdown)
        try:
            value = self._await(self.controller.read_stage(command_id), deadline_s, shutdown)
        except StageReceiptMissingError:
            return None
        if not isinstance(value, Mapping):
            raise StageProtocolError("stage_receipt_invalid")
        submitted_digest = self._submitted_intents.get(command_id)
        if submitted_digest is not None and value.get("intentDigest") is None:
            value = {**value, "intentDigest": submitted_digest}
        return cast(Mapping[str, Any], value)

    def _intent_digest(
        self,
        command: dict[str, Any],
        *,
        tests_command: str | None,
        target_id: str | None,
    ) -> str:
        """Authenticate every nested and sibling field before dispatch or replay."""
        try:
            return stage_contract.envelope_digest(
                command,
                tests_command=tests_command,
                target_id=target_id,
                reservation_paths=self.reservation_paths,
                pull_request=self.pull_request,
            )
        except ValueError as exc:
            raise StageProtocolError(f"stage_intent_invalid:{exc}") from exc

    def _bind_receipt_intent(
        self,
        receipt: Mapping[str, Any],
        intent_digest: str,
        *,
        envelope_required: bool,
    ) -> None:
        recorded = receipt.get("intentDigest")
        command_id = receipt.get("commandId")
        if recorded is None:
            # Legacy receipts can prove only the closed command. Envelope-bearing
            # intent requires an explicit durable digest before read-first replay.
            if (
                envelope_required
                and receipt.get("status") not in {"pending", "accepted"}
                and (
                    isinstance(command_id, str)
                    and self._submitted_intents.get(command_id) is not None
                )
            ):
                raise StageProtocolError("stage_receipt_intent_missing")
            return
        if recorded != intent_digest:
            raise StageProtocolError("stage_intent_mismatch")

    def dispatch(
        self,
        command: dict[str, Any],
        *,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
        tests_command: str | None = None,
        target_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Read the recorded receipt first; submit only when unrecorded.

        One command ID is one immutable intent. A recorded command is never
        resent: callers must not re-submit an ID that already carries a
        receipt.
        """
        command_id = command.get("commandId")
        if not isinstance(command_id, str) or _IDENTIFIER_RE.fullmatch(command_id) is None:
            raise StageProtocolError("stage_command_invalid")
        effective_tests = tests_command if tests_command is not None else self.tests_command
        effective_target = target_id if target_id is not None else self.target_id
        intent_digest = self._intent_digest(
            command, tests_command=effective_tests, target_id=effective_target
        )
        envelope_required = bool(
            effective_tests is not None
            or effective_target is not None
            or self.reservation_paths
            or self.pull_request is not None
        )
        self._require_budget(deadline_s, shutdown)
        receipt = self._read_receipt(command_id, deadline_s=deadline_s, shutdown=shutdown)
        if receipt is not None:
            self._bind_receipt_intent(receipt, intent_digest, envelope_required=envelope_required)
            self._submitted_intents[command_id] = intent_digest
            return receipt
        self._require_budget(deadline_s, shutdown)
        try:
            value = self._await(
                self.controller.submit_stage(
                    command,
                    tests_command=effective_tests,
                    target_id=effective_target,
                    reservation_paths=self.reservation_paths,
                    pull_request=self.pull_request,
                    intent_digest=intent_digest,
                ),
                deadline_s,
                shutdown,
            )
        except StageReceiptMissingError as exc:
            raise StageProtocolError("stage_submit_not_confirmed") from exc
        if not isinstance(value, Mapping):
            raise StageProtocolError("stage_receipt_invalid")
        self._submitted_intents[command_id] = intent_digest
        self._bind_receipt_intent(value, intent_digest, envelope_required=False)
        return {**value, "intentDigest": intent_digest}

    def wait_for_terminal(
        self,
        command: dict[str, Any],
        *,
        deadline_s: float | None,
        shutdown: threading.Event | None,
    ) -> Mapping[str, Any]:
        """Wait for the terminal receipt of one immutable command ID."""
        command_id = command.get("commandId")
        if not isinstance(command_id, str):
            raise StageProtocolError("stage_command_invalid")
        while True:
            self._require_budget(deadline_s, shutdown)
            receipt = self._read_receipt(command_id, deadline_s=deadline_s, shutdown=shutdown)
            if receipt is None:
                raise StageProtocolError("stage_receipt_missing")
            intent_digest = self._submitted_intents.get(command_id)
            if intent_digest is not None:
                self._bind_receipt_intent(receipt, intent_digest, envelope_required=False)
            status = receipt.get("status")
            if status in {"pending", "accepted"}:
                remaining = deadline_s - self.monotonic() if deadline_s is not None else 0.0
                if remaining <= 0:
                    raise StageProtocolError("stage_wait_budget_exhausted")
                if shutdown is not None and shutdown.wait(min(self.poll_interval_s, remaining)):
                    raise StageProtocolError("stage_shutdown_requires_reconciliation")
                continue
            if status in {"completed", "failed", "blocked"}:
                return receipt
            raise StageProtocolError("stage_unknown_status")

    def _completed_result(
        self,
        receipt: Mapping[str, Any],
        *,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
    ) -> Mapping[str, Any]:
        result = receipt.get("result")
        if isinstance(result, Mapping):
            return result
        # A terminal receipt may carry the stage result by reference: the
        # reference points at the whole document. Resolve it through the
        # private channel (bounded by the caller's deadline) and parse it;
        # bind_result authenticates the binding to the command afterwards.
        reference = receipt.get("resultRef")
        if not isinstance(reference, str) or not reference:
            raise StageProtocolError("stage_result_missing")
        body = self.read_body(reference, deadline_s=deadline_s, shutdown=shutdown)
        try:
            value = stage_contract.decode_object(body)
        except ValueError as exc:
            raise StageProtocolError("stage_result_invalid") from exc
        if not isinstance(value, Mapping):
            raise StageProtocolError("stage_result_invalid")
        return value

    # -- Resume and completion --------------------------------------------

    def execute(
        self,
        command: dict[str, Any],
        *,
        deadline_s: float,
        shutdown: threading.Event | None,
        expected_head: str | None = None,
        tests_command: str | None = None,
        target_id: str | None = None,
    ) -> VerifiedStageResult:
        """Run one immutable command to a verified terminal outcome.

        One executor instance may execute at most one command: a fresh
        executor must resume through :meth:`resume` to keep the read-first
        contract.
        """
        command_id = command.get("commandId")
        if not isinstance(command_id, str):
            raise StageProtocolError("stage_command_invalid")
        effective_tests = tests_command if tests_command is not None else self.tests_command
        effective_target = target_id if target_id is not None else self.target_id
        intent_digest = self._intent_digest(
            command, tests_command=effective_tests, target_id=effective_target
        )
        with self._lock:
            if self._used:
                # The same immutable command resumes without resubmitting only
                # when every nested and sibling intent field is unchanged.
                if command_id == self._used_command_id:
                    if intent_digest != self._used_intent_digest:
                        raise StageProtocolError("stage_intent_mismatch")
                    return self.resume(
                        command,
                        deadline_s=deadline_s,
                        shutdown=shutdown,
                        expected_head=expected_head,
                        tests_command=effective_tests,
                        target_id=effective_target,
                    )
                raise StageProtocolError("stage_new_admission_required")
            self._used = True
            self._used_command_id = command_id
            self._used_intent_digest = intent_digest
        self.dispatch(
            command,
            deadline_s=deadline_s,
            shutdown=shutdown,
            tests_command=effective_tests,
            target_id=effective_target,
        )
        terminal = self.wait_for_terminal(command, deadline_s=deadline_s, shutdown=shutdown)
        status = terminal.get("status")
        if status != "completed":
            raise StageProtocolError(f"stage_{status or 'unknown'}")
        return self.verify_completed(
            command,
            self._completed_result(terminal, deadline_s=deadline_s, shutdown=shutdown),
            deadline_s=deadline_s,
            shutdown=shutdown,
            expected_head=expected_head,
        )

    def resume(
        self,
        command: dict[str, Any],
        *,
        deadline_s: float,
        shutdown: threading.Event | None,
        expected_head: str | None = None,
        tests_command: str | None = None,
        target_id: str | None = None,
    ) -> VerifiedStageResult:
        """Resume an immutable command: read the recorded receipt, never resend.

        Pending and accepted receipts are waited on. A completed receipt is
        verified and returned. A failed or blocked receipt raises; an unknown
        state raises ``stage_reconciliation_required``.
        """
        command_id = command.get("commandId")
        if not isinstance(command_id, str):
            raise StageProtocolError("stage_command_invalid")
        effective_tests = tests_command if tests_command is not None else self.tests_command
        effective_target = target_id if target_id is not None else self.target_id
        intent_digest = self._intent_digest(
            command, tests_command=effective_tests, target_id=effective_target
        )
        envelope_required = bool(
            effective_tests is not None
            or effective_target is not None
            or self.reservation_paths
            or self.pull_request is not None
        )
        self._require_budget(deadline_s, shutdown)
        receipt = self._read_receipt(command_id, deadline_s=deadline_s, shutdown=shutdown)
        if receipt is None:
            raise StageProtocolError("stage_resume_missing")
        self._bind_receipt_intent(receipt, intent_digest, envelope_required=envelope_required)
        self._submitted_intents[command_id] = intent_digest
        if receipt.get("status") in {"pending", "accepted"}:
            receipt = self.wait_for_terminal(command, deadline_s=deadline_s, shutdown=shutdown)
        if receipt.get("status") == "completed":
            return self.verify_completed(
                command,
                self._completed_result(receipt, deadline_s=deadline_s, shutdown=shutdown),
                deadline_s=deadline_s,
                shutdown=shutdown,
                expected_head=expected_head,
            )
        if receipt.get("status") in {"failed", "blocked"}:
            raise StageProtocolError("stage_new_admission_required")
        raise StageProtocolError("stage_reconciliation_required")

    # -- Result verification ----------------------------------------------

    def verify_completed(
        self,
        command: dict[str, Any],
        result: Mapping[str, Any],
        *,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
        expected_head: str | None = None,
    ) -> VerifiedStageResult:
        """Verify one completed result document and its private body."""
        try:
            validated = stage_contract.bind_result(command, result)
        except ValueError as exc:
            raise StageProtocolError(f"stage_result_invalid:{exc}") from exc
        stage = validated.get("stage")
        reference = validated.get("resultRef")
        body: bytes | None = None
        if reference is not None:
            body = self.read_body(reference, deadline_s=deadline_s, shutdown=shutdown)
        if stage == "planning":
            if body is None:
                raise StageProtocolError("stage_plan_body_missing")
            expected = command.get("planSha256")
            if expected is not None and digest_for_body(body) != expected:
                raise StageProtocolError("stage_plan_sha256_mismatch")
        elif stage == "pr_review":
            if body is None:
                raise StageProtocolError("stage_review_body_missing")
            reviewed_head = (
                expected_head if expected_head is not None else command.get("baseRevision")
            )
            if validated.get("headRevision") != reviewed_head:
                raise StageProtocolError("stage_review_head_mismatch")
        return VerifiedStageResult(
            command_id=validated["commandId"],
            stage=validated["stage"],
            outcome=validated["outcome"],
            result=validated,
            body=body,
        )

    # -- Implementation publication verification --------------------------

    @staticmethod
    def _verify_changed_paths(
        reader: GitHubPublicationReader,
        *,
        repository: str,
        number: int,
        changed: Sequence[str],
        reservation_paths: Sequence[str],
    ) -> None:
        """Require exact GitHub/worker paths, then enforce the reservation."""
        try:
            published = set(reader.changed_paths(repository, number))
        except Exception as exc:
            raise StageProtocolError("stage_publication_readback_failed") from exc
        if published != set(changed):
            raise StageProtocolError("stage_publication_changed_paths_mismatch")
        reservation = set(reservation_paths)
        for path in changed:
            if path not in reservation:
                raise StageProtocolError("stage_publication_path_outside_reservation")

    def _check_publication_intent(
        self,
        validated: Mapping[str, Any],
        *,
        branch: str,
        expected_head: str,
        number: int,
        reservation_paths: Sequence[str],
    ) -> None:
        """Require GitHub and the admitted result to describe one PR."""
        published = validated.get("pullRequest")
        if not isinstance(published, Mapping) or published.get("number") != number:
            raise StageProtocolError("stage_publication_pull_request_mismatch")
        if self.pull_request is not None and (
            self.pull_request.get("number") != number
            or self.pull_request.get("headRefName") != branch
            or self.pull_request.get("headRefOid") != expected_head
            or set(reservation_paths) != set(self.reservation_paths)
        ):
            raise StageProtocolError("stage_publication_intent_mismatch")

    def _check_pull_request_record(
        self,
        pull_request: Any,
        *,
        reader: GitHubPublicationReader,
        repository: str,
        branch: str,
        expected_base: str,
        expected_head: str,
        issue: int,
    ) -> None:
        """Require one open PR whose base contains the admitted revision."""
        if not isinstance(pull_request, Mapping):
            raise StageProtocolError("stage_publication_missing_pull_request")
        state = pull_request.get("state")
        if not isinstance(state, str) or state.upper() != "OPEN":
            raise StageProtocolError("stage_publication_pull_request_not_open")
        published_base = pull_request.get("base")
        if not isinstance(published_base, str) or not published_base:
            raise StageProtocolError("stage_publication_base_mismatch")
        if published_base != expected_base:
            # The PR base branch can advance after admission. Accept the
            # admitted base only when it is still an ancestor of the PR base.
            is_ancestor = getattr(reader, "is_ancestor", None)
            if is_ancestor is None or not is_ancestor(repository, expected_base, published_base):
                raise StageProtocolError("stage_publication_base_mismatch")
        if pull_request.get("headRefName") != branch:
            raise StageProtocolError("stage_publication_head_branch_mismatch")
        if pull_request.get("headRefOid") != expected_head:
            raise StageProtocolError("stage_publication_head_oid_mismatch")
        if not _has_closes_line(pull_request.get("body"), issue):
            raise StageProtocolError("stage_publication_missing_closes_line")

    def verify_publication(
        self,
        command: dict[str, Any],
        result: Mapping[str, Any],
        *,
        reader: GitHubPublicationReader,
        reservation_paths: Sequence[str],
        expected_base: str,
        expected_head: str,
        number: int,
        issue: int,
    ) -> None:
        """Verify one completed implementation result against GitHub.

        The control node accepts a result only from the GitHub record: the
        branch exists with the recorded head, the pull request exists on the
        recorded base with a ``Closes #<issue>`` line, GitHub and worker report
        exactly the same changed paths inside the accepted reservation, and
        the result digest matches.
        """
        repository = command.get("repository")
        try:
            validated = stage_contract.bind_result(command, result)
        except ValueError as exc:
            raise StageProtocolError(f"stage_result_invalid:{exc}") from exc
        if not isinstance(repository, str) or not repository:
            raise StageProtocolError("stage_publication_repository_invalid")
        branch = validated.get("branch")
        if not isinstance(branch, str) or branch != command.get("branch"):
            raise StageProtocolError("stage_publication_branch_invalid")
        if validated.get("headRevision") != expected_head:
            raise StageProtocolError("stage_publication_head_mismatch")
        expected_url = f"https://github.com/{repository}/pull/{number}"
        published = validated.get("pullRequest")
        if isinstance(published, Mapping) and published.get("url") != expected_url:
            raise StageProtocolError("stage_publication_pull_request_mismatch")
        if issue != command.get("issue"):
            raise StageProtocolError("stage_publication_pull_request_mismatch")
        self._check_publication_intent(
            validated,
            branch=branch,
            expected_head=expected_head,
            number=number,
            reservation_paths=reservation_paths,
        )
        try:
            head = reader.branch_head(repository, branch)
        except Exception as exc:
            raise StageProtocolError("stage_publication_readback_failed") from exc
        if head is None or head != expected_head:
            raise StageProtocolError("stage_publication_branch_head_mismatch")
        try:
            pull_request = reader.pull_request(repository, number)
        except Exception as exc:
            raise StageProtocolError("stage_publication_readback_failed") from exc
        self._check_pull_request_record(
            pull_request,
            reader=reader,
            repository=repository,
            branch=branch,
            expected_base=expected_base,
            expected_head=expected_head,
            issue=issue,
        )
        changed = validated.get("changedPaths") or []
        self._verify_changed_paths(
            reader,
            repository=repository,
            number=number,
            changed=changed,
            reservation_paths=reservation_paths,
        )


@dataclass(frozen=True)
class StageSetup:
    """One admitted control-side worker-route setup."""

    executor: StageExecutor
    placement: StagePlacement


def stage_executor_from_config(
    config: Any,
    *,
    loop: Any,
    monotonic: Callable[[], float] = monotonic,
    poll_interval_s: float = 0.1,
    consumer: str = "stage-control",
) -> StageExecutor | None:
    """Build the control-side executor from explicit fleet-stage config.

    The caller owns the client and the channel. Returns ``None`` when the
    config carries no explicit fleet-stage wiring, which keeps the legacy
    route unchanged.
    """
    client = getattr(config, "fleet_management_client", None)
    channel = getattr(config, "stage_channel", None)
    if client is None or channel is None:
        return None
    return StageExecutor(
        controller=FleetStageController(client),
        channel=channel,
        loop=loop,
        monotonic=monotonic,
        poll_interval_s=poll_interval_s,
        consumer=consumer,
    )


def resolve_stage_setup(item: Any, ctx: Any) -> StageSetup | None:
    """Resolve the worker-route setup for one item.

    The payload override wins (explicit injection). Otherwise the config
    supplies an explicit ``stage_setup_factory``; when neither is present
    the legacy route is used.
    """
    executor = item.payload.get("_stage_executor") if item is not None else None
    placement = item.payload.get("_stage_placement") if item is not None else None
    if isinstance(executor, StageExecutor):
        # An explicit executor injection always requires its placement.
        if not isinstance(placement, StagePlacement):
            raise StageProtocolError("stage_placement_invalid")
        return StageSetup(executor=executor, placement=placement)
    factory = getattr(getattr(ctx, "config", None), "stage_setup_factory", None)
    if callable(factory):
        # The production placement route resolves a fresh executor on demand;
        # every command gets a new instance and never reuses one.
        setup = factory(item, ctx)
        if isinstance(setup, StageSetup) and isinstance(setup.executor, StageExecutor):
            return setup
    return None
