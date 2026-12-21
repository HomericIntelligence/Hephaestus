"""Execute one admitted Fleet job within its existing source lease."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, cast

import hephaestus.agents.codex_adapter_admission as codex_adapter_admission
from hephaestus.agents.execution_policy import AgentOperation, AgentRole, SessionLifecycle
from hephaestus.agents.runtime import requires_codex_implementation_isolation
from hephaestus.agents.workspace import SourceLane, WorkspaceBinding, WorkspaceKind
from hephaestus.automation.current_plan import CurrentPlanRead
from hephaestus.automation.review_journal import PlanDiscoveryStatus
from hephaestus.fleet.job_results import MAX_ANSWER_BYTES, digest, encoded
from hephaestus.fleet.stage_contract import PIPELINE_SESSION_STAGE
from hephaestus.git.source_worktree import FleetAttemptFence, SourceWorkspaceReceipt

from .job_results import JobResult
from .stage_executor import (
    FleetStageController,
    GitHubPublicationReader,
    StageChannel,
    StageExecutor,
    StagePlacement as StagePlacement,
    StageProtocolError,
    StageReceiptMissingError,
    VerifiedStageResult,
    digest_for_body,
)

if TYPE_CHECKING:
    from .coordinator_types import PipelineConfig
    from .jobs import AgentJob
    from .stage_github import StageGitHub

_MAX_PRIVATE_INPUT = 128 * 1024
_MAX_PRIVATE_FRAME = 1024 * 1024
_ASSIGNMENT_FIELDS = frozenset(
    {
        "workerId",
        "poolId",
        "host",
        "allocationId",
        "generation",
        "sessionId",
        "taskId",
        "executionId",
        "agentId",
        "workspace",
        "stage",
        "domain",
        "hmasRole",
        "issueUrl",
    }
)
_COMMAND_OWNER_FIELDS = ("taskId", "agentId", "sessionId", "executionId", "workspace", "stage")
_PLACEMENT_ASSIGNMENT_FIELDS = _ASSIGNMENT_FIELDS - {"workspace"}
_STAGE_SETTLED = frozenset({"completed", "failed"})
_STAGE_RECORD_FIELDS = frozenset(
    {
        "schema",
        "commandId",
        "workspaceKey",
        "branch",
        "headRevision",
        "outcome",
        "answer",
        "error",
        "sha256",
    }
)
_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,256}")
_REVISION_RE = re.compile(r"[0-9a-f]{40}")

MODE_LOCAL_SOURCE = "local-source"
MODE_PLACEMENT = "placement"


class FleetProtocolError(ValueError):
    """Reject an unconfirmed boundary without requesting another turn."""


class FleetNewAdmissionRequiredError(Exception):
    """Require a new admission before a later stage can start."""


def _identity(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 1024


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise FleetProtocolError(reason)


def _require_instance[T](value: object, expected: type[T], reason: str) -> T:
    _require(isinstance(value, expected), reason)
    return cast(T, value)


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FleetProtocolError("fleet_record_invalid")
    _require(len(encoded(value)) <= _MAX_PRIVATE_FRAME, "fleet_record_limit")
    return value


def _matches(record: Mapping[str, object], expected: Mapping[str, object]) -> bool:
    return all(
        type(record.get(key)) is type(value) and record.get(key) == value
        for key, value in expected.items()
    )


@dataclass(frozen=True)
class FleetAttempt:
    """Bind one existing admission without replacing the controller record."""

    repository: str
    issue: int
    plan_sha256: str
    assignment: Mapping[str, object] = field(default_factory=dict)
    provider_thread_id: str = ""
    lease_id: str = ""
    lease_binding_digest: str = ""
    job_id: str = ""
    command_id: str = ""
    idempotency_key: str = ""
    input_reference: str = ""
    workspace: WorkspaceBinding | None = None
    source_receipt: SourceWorkspaceReceipt | None = None
    mode: str = MODE_PLACEMENT
    stage: str = "implementation"
    placement: StagePlacement | None = None
    local_source: bool = False
    branch: str = ""
    # The coordinator replaces this caller hint with the admitted plan scope.
    reserved_paths: frozenset[str] = frozenset()
    # The placement route passes an ordered tuple; both forms describe one
    # reservation and are kept consistent.
    reservation_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Freeze the bounded admission references before constructing input."""
        if self.reservation_paths and not self.reserved_paths:
            object.__setattr__(self, "reserved_paths", frozenset(self.reservation_paths))
        elif self.reserved_paths and not self.reservation_paths:
            object.__setattr__(self, "reservation_paths", tuple(sorted(self.reserved_paths)))
        _require(self.mode in {MODE_LOCAL_SOURCE, MODE_PLACEMENT}, "fleet_mode_invalid")
        _require(type(self.issue) is int and self.issue > 0, "fleet_issue_invalid")
        _require(
            isinstance(self.repository, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository) is not None,
            "fleet_repository_invalid",
        )
        _require(_sha(self.plan_sha256), "fleet_digest_invalid")
        for value in (
            self.provider_thread_id,
            self.lease_id,
            self.job_id,
            self.command_id,
            self.idempotency_key,
        ):
            if value:
                _require(_identity(value), "fleet_identity_invalid")
        if self.input_reference:
            _require(
                re.fullmatch(r"[0-9a-f]{32}\.json", self.input_reference) is not None,
                "fleet_input_reference_invalid",
            )
        _require(
            isinstance(self.reserved_paths, frozenset)
            and all(_identity(path) and not path.startswith("/") for path in self.reserved_paths),
            "fleet_reservation_invalid",
        )
        if self.assignment:
            _require(
                self.assignment.get("issueUrl")
                == f"https://github.com/{self.repository}/issues/{self.issue}",
                "fleet_issue_mismatch",
            )
        if self.local_source:
            self._validate_local_source()
        else:
            self._validate_placement()
        object.__setattr__(self, "assignment", MappingProxyType(dict(self.assignment)))

    def _validate_assignment(self, expected: frozenset[str]) -> None:
        _require(set(self.assignment) == expected, "fleet_assignment_invalid")
        for key, value in self.assignment.items():
            if key == "generation":
                _require(type(value) is int and value > 0, "fleet_generation_invalid")
            elif key != "allocationId" or value is not None:
                _require(_identity(value), "fleet_identity_invalid")
        _require(
            self.assignment["stage"] == "implementation",
            "fleet_implementation_admission_required",
        )

    def _validate_local_source(self) -> None:
        _require(_sha(self.lease_binding_digest), "fleet_digest_invalid")
        for value in (
            self.provider_thread_id,
            self.lease_id,
            self.job_id,
            self.command_id,
            self.idempotency_key,
        ):
            _require(_identity(value), "fleet_identity_invalid")
        _require(
            re.fullmatch(r"[0-9a-f]{32}\.json", self.input_reference) is not None,
            "fleet_input_reference_invalid",
        )
        self._validate_assignment(_ASSIGNMENT_FIELDS)
        _require(self.placement is None, "fleet_source_conflict")
        workspace = _require_instance(self.workspace, WorkspaceBinding, "fleet_source_required")
        _require(
            workspace.kind is WorkspaceKind.SOURCE
            and workspace.lane is SourceLane.IMPLEMENTATION
            and workspace.schema_version == 1
            and not workspace.detached
            and workspace.item_number == self.issue
            and isinstance(workspace.repository, str)
            and workspace.repository in {self.repository, self.repository.rsplit("/", 1)[-1]}
            and workspace.reusable_root is not None,
            "fleet_source_invalid",
        )
        receipt = _require_instance(
            self.source_receipt, SourceWorkspaceReceipt, "fleet_source_receipt_invalid"
        )
        _require(
            workspace.reusable_root is not None
            and receipt.to_binding(workspace.reusable_root) == workspace
            and bool(receipt.branch),
            "fleet_source_receipt_invalid",
        )
        _require(self.assignment["workspace"] == str(workspace.cwd), "fleet_workspace_mismatch")

    def _validate_placement(self) -> None:
        _require(self.workspace is None and self.source_receipt is None, "fleet_source_conflict")
        placement = _require_instance(self.placement, StagePlacement, "fleet_placement_invalid")
        _require(
            isinstance(self.branch, str)
            and _BRANCH_RE.fullmatch(self.branch) is not None
            and ".." not in self.branch
            and not self.branch.startswith("-"),
            "fleet_branch_invalid",
        )
        if not self.assignment:
            return
        self._validate_assignment(_PLACEMENT_ASSIGNMENT_FIELDS)
        _require(
            self.assignment["workerId"] == placement.worker_id
            and self.assignment["poolId"] == placement.pool_id
            and self.assignment["host"] == placement.host
            and self.assignment["allocationId"] == placement.allocation_id
            and self.assignment["generation"] == placement.generation,
            "fleet_placement_mismatch",
        )

    @property
    def binding_digest(self) -> str:
        """Hash the immutable references for private correlation only."""
        if not self.local_source:
            return digest(
                {
                    "repository": self.repository,
                    "issue": self.issue,
                    "planSha256": self.plan_sha256,
                    "placement": self.placement.to_dict() if self.placement is not None else None,
                    "branch": self.branch,
                    "providerThreadId": self.provider_thread_id,
                    "leaseId": self.lease_id,
                    "leaseBindingDigest": self.lease_binding_digest,
                    "jobId": self.job_id,
                    "commandId": self.command_id,
                    "idempotencyKey": self.idempotency_key,
                    "inputRef": self.input_reference,
                }
            )
        return digest(
            {
                "repository": self.repository,
                "issue": self.issue,
                "stage": self.stage,
                "planSha256": self.plan_sha256,
                "workspace": self.workspace.to_dict() if self.workspace is not None else None,
                "sourceReceipt": (
                    self.source_receipt.to_dict() if self.source_receipt is not None else None
                ),
                "assignment": dict(self.assignment),
                "providerThreadId": self.provider_thread_id,
                "leaseId": self.lease_id,
                "leaseBindingDigest": self.lease_binding_digest,
                "jobId": self.job_id,
                "commandId": self.command_id,
                "idempotencyKey": self.idempotency_key,
            }
        )

    @property
    def owner(self) -> dict[str, object]:
        """Map supported public ownership fields to the private worker schema."""
        if self.local_source:
            assignment = self.assignment
            return {
                **{
                    key: assignment[key]
                    for key in (
                        "workerId",
                        "poolId",
                        "allocationId",
                        "generation",
                        "sessionId",
                        "taskId",
                        "executionId",
                        "agentId",
                        "workspace",
                        "stage",
                    )
                },
                "hostId": assignment["host"],
                "providerThreadId": self.provider_thread_id,
            }
        placement = cast(StagePlacement, self.placement)
        return {
            "workerId": placement.worker_id,
            "poolId": placement.pool_id,
            "hostId": placement.host,
            "allocationId": placement.allocation_id,
            "generation": placement.generation,
            "workspaceKey": placement.workspace_key,
            "baseRevision": placement.base_revision,
            "stage": self.stage,
        }


class FleetController(Protocol):
    """Use the supported caller-owned Agamemnon client."""

    async def fleet_get(self, kind: str, resource_id: str) -> dict[str, Any] | None:
        """Read an existing controller resource, or return None before admission."""

    async def fleet_command(
        self, kind: str, resource_id: str, operation: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Submit one control command through the canonical controller."""


class FleetStageExecutor(StageExecutor):
    """Keep legacy execution while adding the admitted-intent control seam."""

    def __init__(
        self,
        *args: Any,
        plan_seal_result: Callable[[int, bytes, Mapping[str, Any], VerifiedStageResult], str]
        | None = None,
        **kwargs: Any,
    ) -> None:
        """Store the seal callable and dispatch intent beside the base."""
        super().__init__(*args, **kwargs)
        self._plan_seal_result = plan_seal_result
        self._dispatch_intent: dict[str, Any] | None = None

    def verify_completed(
        self,
        command: dict[str, Any],
        result: Mapping[str, Any],
        *,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
        expected_head: str | None = None,
    ) -> VerifiedStageResult:
        """Verify a revised plan against its result, not the superseded digest."""
        verified_command = command
        if command.get("stage") == "planning" and command.get("planSha256") is not None:
            verified_command = {**command, "planSha256": None}
        return super().verify_completed(
            verified_command,
            result,
            deadline_s=deadline_s,
            shutdown=shutdown,
            expected_head=expected_head,
        )

    def seal_plan_result(
        self,
        issue: int,
        body: bytes,
        command: Mapping[str, Any],
        outcome: VerifiedStageResult,
    ) -> str:
        """Atomically seal one verified worker plan through its owning executor."""
        if self._plan_seal_result is None:
            raise StageProtocolError("fleet_plan_seal_unavailable")
        return self._plan_seal_result(issue, body, command, outcome)

    def execute_with_intent(
        self,
        command: dict[str, Any],
        *,
        reservation_paths: Sequence[str],
        tests_command: str | None,
        target_id: str | None,
        pull_request_number: int | None,
        deadline_s: float,
        shutdown: threading.Event | None,
        expected_head: str | None = None,
    ) -> VerifiedStageResult:
        """Bind every non-contract intent field before the first dispatch."""
        target = target_id if target_id is not None else self.target_id
        tests = tests_command if tests_command is not None else self.tests_command
        if not isinstance(target, str) or not target.strip():
            raise StageProtocolError("stage_target_id_required")
        if pull_request_number is not None and (
            type(pull_request_number) is not int or pull_request_number <= 0
        ):
            raise StageProtocolError("stage_pull_request_identity_invalid")
        paths = tuple(reservation_paths)
        if any(
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            for path in paths
        ):
            raise StageProtocolError("fleet_reservation_invalid")
        if command.get("stage") == "implementation" and (
            not isinstance(tests, str) or not tests.strip()
        ):
            raise StageProtocolError("fleet_tests_command_required")
        self._dispatch_intent = {
            "repository": command.get("repository"),
            "issue": command.get("issue"),
            "branch": command.get("branch"),
            "pullRequestNumber": pull_request_number,
            "promptRef": command.get("promptRef"),
            "promptSha256": command.get("promptSha256"),
            "planSha256": command.get("planSha256"),
            "targetId": target,
            "testsCommand": tests,
            "reservationPaths": list(paths),
        }
        try:
            return self.execute(
                command,
                deadline_s=deadline_s,
                shutdown=shutdown,
                expected_head=expected_head,
                tests_command=tests,
                target_id=target,
            )
        finally:
            self._dispatch_intent = None

    def dispatch(
        self,
        command: dict[str, Any],
        *,
        deadline_s: float | None = None,
        shutdown: threading.Event | None = None,
        tests_command: str | None = None,
        target_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Keep the complete admitted intent beside the canonical command."""
        if self._dispatch_intent is None:
            return super().dispatch(
                command,
                deadline_s=deadline_s,
                shutdown=shutdown,
                tests_command=tests_command,
                target_id=target_id,
            )
        command_id = command.get("commandId")
        if not isinstance(command_id, str):
            raise StageProtocolError("stage_command_invalid")
        self._require_budget(deadline_s, shutdown)
        receipt = self._read_receipt(command_id, deadline_s=deadline_s, shutdown=shutdown)
        if receipt is not None:
            return receipt
        self._require_budget(deadline_s, shutdown)
        try:
            value = self._await(
                self.controller.submit_stage(
                    command,
                    tests_command=tests_command,
                    target_id=target_id,
                    reservation_paths=self.reservation_paths,
                    pull_request=self.pull_request,
                    intent_digest=self._intent_digest(
                        command,
                        tests_command=tests_command,
                        target_id=target_id,
                    ),
                ),
                deadline_s,
                shutdown,
            )
        except StageReceiptMissingError as exc:
            raise StageProtocolError("stage_submit_not_confirmed") from exc
        if not isinstance(value, Mapping):
            raise StageProtocolError("stage_receipt_invalid")
        return value


class PrivateWorkerExchange(Protocol):
    """Use the existing bounded private worker attachment."""

    def __call__(self, message: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Exchange one bounded private worker message."""


class FleetJobExecutor(Protocol):
    """Consume private Fleet evidence without granting admission."""

    @property
    def attempt(self) -> FleetAttempt:
        """Return the caller's existing admission references."""

    def execute(
        self,
        job: AgentJob,
        cwd: Path,
        *,
        deadline_s: float,
        shutdown: threading.Event,
        source_fence: FleetAttemptFence | None = None,
    ) -> JobResult:
        """Return one result while the worker retains its source lease."""


def is_initial_implementation(job: AgentJob) -> bool:
    """Identify the only model operation supported by the initial Fleet route."""
    request = job.execution_request
    return (
        request is not None
        and request.role is AgentRole.IMPLEMENTER
        and request.operation is AgentOperation.IMPLEMENT
        and request.lifecycle is SessionLifecycle.START_NEW
        and job.descr == "implement"
        and job.resume_session_id is None
        and job.resume_binding is None
    )


def _private_directory(path: Path, workspace: Path | None) -> int:
    canonical = path.resolve(strict=True)
    _require(path.is_absolute() and path == canonical, "fleet_spool_path_invalid")
    shared = (
        Path("/tmp"),  # nosec B108 - explicit shared-scratch blocklist entry
        Path("/var/tmp"),  # nosec B108 - explicit shared-scratch blocklist entry
        Path("/private/var/folders"),
        Path(tempfile.gettempdir()),
    )
    _require(
        not any(canonical.is_relative_to(root.resolve()) for root in shared),
        "fleet_spool_in_shared_scratch",
    )
    if workspace is not None:
        _require(
            not canonical.is_relative_to(workspace) and not workspace.is_relative_to(canonical),
            "fleet_spool_workspace_overlap",
        )
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    observed = os.fstat(descriptor)
    if observed.st_uid != os.getuid() or observed.st_mode & 0o077:
        os.close(descriptor)
        raise FleetProtocolError("fleet_spool_owner_or_mode")
    return descriptor


def _read_input(directory: int, reference: str) -> bytes:
    descriptor = os.open(reference, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        before = os.fstat(descriptor)
        _require(
            stat.S_ISREG(before.st_mode)
            and before.st_nlink == 1
            and before.st_uid == os.getuid()
            and not before.st_mode & 0o077,
            "fleet_input_owner_or_mode",
        )
        _require(before.st_size <= _MAX_PRIVATE_INPUT, "fleet_input_limit")
        data = bytearray()
        while len(data) <= _MAX_PRIVATE_INPUT:
            part = os.read(descriptor, min(8192, _MAX_PRIVATE_INPUT + 1 - len(data)))
            if not part:
                break
            data.extend(part)
        after = os.fstat(descriptor)
        _require(
            (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and len(data) <= _MAX_PRIVATE_INPUT,
            "fleet_input_changed",
        )
        return bytes(data)
    finally:
        os.close(descriptor)


def _write_input(path: Path, attempt: FleetAttempt, prompt: str) -> None:
    assignment = attempt.assignment
    data = encoded(
        {
            "schema": "hi/fleet/private-input/v1",
            "commandId": attempt.command_id,
            "workerId": assignment["workerId"],
            "generation": assignment["generation"],
            "sessionId": assignment["sessionId"],
            "kind": "input",
            "text": prompt,
        }
    )
    _require(len(data) <= _MAX_PRIVATE_INPUT, "fleet_input_limit")
    workspace_path = attempt.workspace.cwd if attempt.workspace is not None else None
    directory = _private_directory(path, workspace_path)
    try:
        try:
            descriptor = os.open(
                attempt.input_reference,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
        except FileExistsError:
            _require(
                _read_input(directory, attempt.input_reference) == data, "fleet_input_conflict"
            )
            return
        try:
            remaining = memoryview(data)
            while remaining:
                written = os.write(descriptor, remaining)
                _require(written > 0, "fleet_input_write_failed")
                remaining = remaining[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(directory)
        _require(_read_input(directory, attempt.input_reference) == data, "fleet_input_unconfirmed")
    finally:
        os.close(directory)


@dataclass(frozen=True)
class _WorkerPlanSeal:
    """Keep the current private plan and its result identity together."""

    issue: int
    body: str
    sha256: str
    result_ref: str | None
    result_digest: str | None
    finalized: bool


class FleetExecutor:
    """Consume one admitted private turn while the normal worker holds its source."""

    def __init__(
        self,
        attempt: FleetAttempt,
        *,
        client: FleetController,
        loop: asyncio.AbstractEventLoop,
        private_spool: Path | None = None,
        plan_reader: Callable[[], CurrentPlanRead],
        worker_exchange: PrivateWorkerExchange | None = None,
        github: StageGitHub | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        poll_interval_s: float = 0.1,
        channel: StageChannel | None = None,
        github_reader: GitHubPublicationReader | None = None,
        reservation_paths: tuple[str, ...] | None = None,
        consumer: str = "stage-control",
        tests_command: str | None = None,
        target_id: str | None = None,
    ) -> None:
        """Keep credentials and event-loop lifetime with the supplied client."""
        _require(0 <= poll_interval_s <= 1, "fleet_poll_interval_invalid")
        if target_id is not None:
            _require(
                _identity(target_id) and bool(target_id.strip()),
                "fleet_target_id_invalid",
            )
        if tests_command is not None:
            _require(
                isinstance(tests_command, str) and bool(tests_command.strip()),
                "fleet_tests_command_invalid",
            )
        if attempt.local_source:
            _require(worker_exchange is not None, "fleet_worker_exchange_invalid")
        self.attempt = attempt
        self.client = client
        self.loop = loop
        self.private_spool = private_spool
        self.worker_exchange = worker_exchange
        self.github = github
        self.plan_reader = plan_reader
        self.monotonic = monotonic
        self.poll_interval_s = poll_interval_s
        self._used = False
        self._lock = threading.Lock()
        self._github_reader = github_reader
        attempt_reservation = getattr(attempt, "reservation_paths", ())
        self._reservation_paths = tuple(reservation_paths or attempt_reservation)
        _require(
            self._reservation_paths == attempt_reservation,
            "fleet_reservation_mismatch",
        )
        self._channel = None
        self._consumer = consumer
        self._stage_executor = None
        self._tests_command = tests_command
        self._target_id = target_id
        self._plan_seal: _WorkerPlanSeal | None = None
        self._private_plan_sha256: str | None = None
        mode = getattr(
            attempt,
            "mode",
            MODE_LOCAL_SOURCE if attempt.local_source else MODE_PLACEMENT,
        )
        if mode == MODE_LOCAL_SOURCE:
            _require(private_spool is not None, "fleet_spool_required")
            _require(worker_exchange is not None, "fleet_worker_exchange_required")
            _require(plan_reader is not None, "fleet_plan_reader_required")
        elif mode == MODE_PLACEMENT:
            _require(plan_reader is not None, "fleet_plan_reader_required")
            if channel is None:
                _require(github is not None, "fleet_channel_required")
            else:
                _require(github_reader is not None, "fleet_github_reader_required")
                self._channel = channel
                self._stage_executor = FleetStageExecutor(
                    controller=FleetStageController(client),
                    channel=channel,
                    loop=loop,
                    monotonic=monotonic,
                    poll_interval_s=poll_interval_s,
                    consumer=consumer,
                    reservation_paths=self._reservation_paths,
                    plan_seal_result=self.seal_worker_plan,
                )
        else:
            raise FleetProtocolError("fleet_mode_invalid")

    def fresh_stage_executor(self) -> StageExecutor:
        """Build a fresh StageExecutor for one further command on this placement.

        The admitted Fleet attempt carries one executor for the implementation
        command; planning and PR review need independent executors built from
        the same client, channel, loop, and budgets so one executor never
        outlives its command.
        """
        if getattr(self.attempt, "mode", MODE_PLACEMENT) != MODE_PLACEMENT:
            raise FleetProtocolError("fleet_not_placement")
        channel = self._channel
        if channel is None:
            raise FleetProtocolError("fleet_channel_required")
        return StageExecutor(
            controller=FleetStageController(self.client),
            channel=channel,
            loop=self.loop,
            monotonic=self.monotonic,
            poll_interval_s=self.poll_interval_s,
            consumer=self._consumer,
            target_id=self._target_id,
        )

    def bind_reservation(self, paths: Iterable[str]) -> None:
        """Bind the accepted file reservation to the admitted plan scope."""
        accepted = tuple(paths)
        self.attempt = replace(
            self.attempt,
            reserved_paths=frozenset(accepted),
            reservation_paths=accepted,
        )
        # The admitted reservation must reach the dispatch before the worker
        # commits or publishes anything; the stage executor is still unused.
        if self._stage_executor is not None:
            self._stage_executor.reservation_paths = accepted

    def bind_private_plan(self, sha256: str) -> None:
        """Record the private plan that this admission's planning step produced."""
        _require(_sha(sha256), "fleet_digest_invalid")
        self._private_plan_sha256 = sha256

    def seal_worker_plan(
        self,
        issue: int,
        body: bytes,
        command: Mapping[str, Any],
        outcome: VerifiedStageResult,
    ) -> str:
        """Atomically seal one verified worker plan through its owning executor."""
        digest_value = hashlib.sha256(body).hexdigest()
        result = outcome.result if hasattr(outcome, "result") else {}
        result_digest = result.get("sha256") if isinstance(result, Mapping) else None
        result_ref = result.get("resultRef") if isinstance(result, Mapping) else None
        self._plan_seal = _WorkerPlanSeal(
            issue=issue,
            body=body.decode("utf-8") if isinstance(body, bytes) else str(body),
            sha256=digest_value,
            result_ref=result_ref if isinstance(result_ref, str) else None,
            result_digest=result_digest if isinstance(result_digest, str) else None,
            finalized=outcome.outcome == "completed",
        )
        return digest_value

    def _remaining(self, deadline: float, shutdown: threading.Event) -> float:
        _require(not shutdown.is_set(), "fleet_shutdown_requires_reconciliation")
        remaining = deadline - self.monotonic()
        _require(remaining > 0, "fleet_deadline_requires_reconciliation")
        return remaining

    def _control(
        self, method: str, args: tuple[Any, ...], deadline: float, shutdown: threading.Event
    ) -> dict[str, Any]:
        self._remaining(deadline, shutdown)
        coroutine = (
            self.client.fleet_get(*args) if method == "get" else self.client.fleet_command(*args)
        )
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            while True:
                try:
                    return _record(
                        future.result(timeout=min(0.1, self._remaining(deadline, shutdown)))
                    )
                except TimeoutError:
                    if future.done():
                        raise
        except BaseException:
            future.cancel()
            raise

    def _private(
        self, message: dict[str, Any], deadline: float, shutdown: threading.Event
    ) -> dict[str, Any]:
        exchange = self.worker_exchange
        _require(exchange is not None, "fleet_worker_exchange_missing")
        if exchange is None:
            raise FleetProtocolError("fleet_worker_exchange_missing")
        response = exchange(message, timeout=min(40.0, self._remaining(deadline, shutdown)))
        self._remaining(deadline, shutdown)
        return _record(response)

    def _placement_record_get(
        self, target_id: str, deadline: float, shutdown: threading.Event
    ) -> dict[str, Any] | None:
        """Read one session record from the legacy session registry."""
        try:
            record = self._control("get", ("sessions", target_id), deadline, shutdown)
        except FleetProtocolError as error:
            if error.args and error.args[0] == "fleet_record_invalid":
                return None
            raise
        if not isinstance(record, dict):
            return None
        return record

    def _start_placement_session(
        self,
        session_id: str,
        placement: StagePlacement,
        deadline_s: float,
        shutdown: threading.Event,
    ) -> None:
        """Send the legacy intake start through the fleet-management boundary."""
        attempt = self.attempt
        body = {
            "schema": "hi/fleet/v1",
            "commandId": attempt.command_id,
            "idempotencyKey": attempt.idempotency_key,
            "generation": placement.generation,
            "targetKind": "sessions",
            "targetId": session_id,
            "operation": "start",
            "workerId": placement.worker_id,
            "payload": {
                "workspace": placement.workspace_key,
                "agentId": "stage-pipeline",
                "taskId": f"task-{attempt.issue}",
                "executionId": f"exec-{attempt.command_id}",
                "stage": PIPELINE_SESSION_STAGE,
                "issueRefs": [f"{attempt.repository}#{attempt.issue}"],
            },
        }
        receipt = self._control(
            "command", ("workers", placement.worker_id, "start", body), deadline_s, shutdown
        )
        if receipt.get("status") != "completed":
            raise FleetProtocolError("fleet_start_failed")
        returned = receipt.get("receipt")
        if not isinstance(returned, dict):
            raise FleetProtocolError("fleet_start_receipt_invalid")
        if returned.get("sessionId") != session_id:
            raise FleetProtocolError("fleet_start_receipt_invalid")

    async def establish_session(self, shutdown: threading.Event | None = None) -> str:
        """Establish the stage session through the legacy intake.

        This is the production path: the legacy ``start`` envelope is sent
        through the same fleet-management boundary the run-stage command uses.
        The start command carries the immutable command identity and the
        admitted workspace key; the worker creates the admitted session, and
        the control reads the returned session id and identity back off the
        legacy receipt. If the caller already supplied ``target_id``, the
        supplied session is verified via the legacy session registry rather
        than trusted blindly. The returned session id — never fabricated —
        is what every route (planning, implementation, PR review) forwards as
        the run-stage ``targetId``.
        """
        attempt = self.attempt
        placement = cast(StagePlacement, attempt.placement)
        worker_id = placement.worker_id
        if self._target_id is not None:
            session_id = self._target_id
        else:
            session_id = f"stage-{attempt.command_id}"
            body = {
                "schema": "hi/fleet/v1",
                "commandId": attempt.command_id,
                "idempotencyKey": attempt.idempotency_key,
                "generation": placement.generation,
                "targetKind": "sessions",
                "targetId": session_id,
                "operation": "start",
                "workerId": worker_id,
                "payload": {
                    "workspace": placement.workspace_key,
                    "agentId": "stage-pipeline",
                    "taskId": f"task-{attempt.issue}",
                    "executionId": f"exec-{attempt.command_id}",
                    "stage": PIPELINE_SESSION_STAGE,
                    "issueRefs": [f"{attempt.repository}#{attempt.issue}"],
                },
            }
            receipt = await self.client.fleet_command("workers", worker_id, "start", body)
            if receipt.get("status") != "completed":
                raise FleetProtocolError("fleet_start_failed")
            returned = receipt.get("receipt")
            if not isinstance(returned, dict):
                raise FleetProtocolError("fleet_start_receipt_invalid")
            if returned.get("sessionId") != session_id:
                raise FleetProtocolError("fleet_start_receipt_invalid")
        return await self._verify_placement_session(session_id, shutdown)

    def _establish_placement_session(self, deadline_s: float, shutdown: threading.Event) -> str:
        """Establish the stage session through the legacy intake (sync caller).

        The runner may establish and re-verify the session asynchronously at
        the top of the run; the implementation route re-validates the same
        session identity on every command, and establishes it when a worker
        has not yet admitted it.
        """
        attempt = self.attempt
        placement = cast(StagePlacement, attempt.placement)
        supplied = self._target_id
        session_id = supplied if supplied is not None else f"stage-{attempt.command_id}"
        record = self._placement_record_get(session_id, deadline_s, shutdown)
        if record is None and supplied is None:
            self._start_placement_session(session_id, placement, deadline_s, shutdown)
            record = self._placement_record_get(session_id, deadline_s, shutdown)
        if not isinstance(record, dict):
            raise FleetProtocolError("fleet_session_missing")
        for key, expected in (
            ("workerId", placement.worker_id),
            ("poolId", placement.pool_id),
            ("hostId", placement.host),
            ("generation", placement.generation),
            ("generation", placement.generation),
        ):
            if record.get(key) != expected:
                raise FleetProtocolError("fleet_session_identity_mismatch")
        if record.get("stage") not in {PIPELINE_SESSION_STAGE, attempt.stage}:
            raise FleetProtocolError("fleet_session_identity_mismatch")
        allocation_id = record.get("allocationId")
        placement_allocation = placement.allocation_id
        if (
            allocation_id is not None
            and placement_allocation is not None
            and allocation_id != placement_allocation
        ):
            raise FleetProtocolError("fleet_session_identity_mismatch")
        if record.get("released") is not False:
            raise FleetProtocolError("fleet_session_released")
        if record.get("admissionReserved") is not True:
            raise FleetProtocolError("fleet_session_not_admitted")
        return session_id

    async def _verify_placement_session(
        self, session_id: str, shutdown: threading.Event | None = None
    ) -> str:
        """Read the admitted session record and validate it against the placement."""
        attempt = self.attempt
        placement = cast(StagePlacement, attempt.placement)
        record = await self.client.fleet_get("sessions", session_id)
        if not isinstance(record, dict):
            raise FleetProtocolError("fleet_session_missing")
        for key, expected in (
            ("workerId", placement.worker_id),
            ("poolId", placement.pool_id),
            ("hostId", placement.host),
            ("generation", placement.generation),
            ("generation", placement.generation),
        ):
            if record.get(key) != expected:
                raise FleetProtocolError("fleet_session_identity_mismatch")
        if record.get("stage") not in {PIPELINE_SESSION_STAGE, attempt.stage}:
            raise FleetProtocolError("fleet_session_identity_mismatch")
        allocation_id = record.get("allocationId")
        placement_allocation = placement.allocation_id
        if (
            allocation_id is not None
            and placement_allocation is not None
            and allocation_id != placement_allocation
        ):
            raise FleetProtocolError("fleet_session_identity_mismatch")
        if record.get("released") is not False:
            raise FleetProtocolError("fleet_session_released")
        if record.get("admissionReserved") is not True:
            raise FleetProtocolError("fleet_session_not_admitted")
        return session_id

    def _session(self, deadline: float, shutdown: threading.Event) -> dict[str, Any]:
        assignment = self.attempt.assignment
        inventory = self._private({"operation": "inventory"}, deadline, shutdown)
        expected = {
            key: self.attempt.owner[key]
            for key in ("workerId", "poolId", "hostId", "allocationId", "generation")
        }
        _require(
            _matches(inventory, expected) and inventory.get("draining") is False,
            "fleet_inventory_mismatch",
        )
        sessions = inventory.get("sessions")
        if not isinstance(sessions, list):
            raise FleetProtocolError("fleet_sessions_invalid")
        matches = [
            value
            for value in sessions
            if isinstance(value, dict) and value.get("sessionId") == assignment["sessionId"]
        ]
        _require(len(matches) == 1, "fleet_session_missing_or_duplicate")
        session = _record(matches[0])
        _require(
            _matches(session, self.attempt.owner)
            and session.get("admissionReserved") is True
            and session.get("released") is False,
            "fleet_private_owner_mismatch",
        )
        return session

    def _validate_local(
        self, job: AgentJob, cwd: Path, deadline: float, shutdown: threading.Event
    ) -> None:
        attempt = self.attempt
        assignment = attempt.assignment
        workspace = _require_instance(attempt.workspace, WorkspaceBinding, "fleet_source_required")
        _require(
            is_initial_implementation(job)
            and requires_codex_implementation_isolation(job.agent)
            and not job.model
            and not job.fallback_model
            and job.fleet_attempt == attempt,
            "fleet_job_requires_new_admission",
        )
        _require(
            job.repo in {attempt.repository, attempt.repository.rsplit("/", 1)[-1]}
            and job.issue == attempt.issue
            and job.workspace == attempt.workspace
            and cwd == workspace.cwd,
            "fleet_job_source_mismatch",
        )
        self.validate_plan(job.prompt_kwargs.get("issue_body"))
        record = self._control("get", ("sessions", assignment["sessionId"]), deadline, shutdown)
        _require(
            _matches(
                record,
                {
                    "schema": "hi/fleet/v1",
                    "kind": "sessions",
                    "id": assignment["sessionId"],
                    **assignment,
                },
            )
            and record.get("claimStatus") in {"claimed", "reserved"}
            and record.get("status") in {"idle", "running", "admitted"},
            "fleet_controller_owner_mismatch",
        )
        worker = self._control("get", ("workers", assignment["workerId"]), deadline, shutdown)
        _require(
            _matches(
                worker,
                {
                    "schema": "hi/fleet/v1",
                    "kind": "workers",
                    "id": assignment["workerId"],
                    **{
                        key: assignment[key]
                        for key in ("poolId", "host", "allocationId", "generation")
                    },
                },
            )
            and worker.get("status") != "draining",
            "fleet_controller_worker_mismatch",
        )
        session = self._session(deadline, shutdown)
        _require(
            session.get("activity") == "idle" and session.get("outcome") is None,
            "fleet_session_not_ready",
        )

    def validate_plan(self, expected_body: object) -> None:
        """Require the current authenticated plan to match this admission.

        A fresh admission (no sealed plan in the current journal) binds the
        admitted digest to the issue body: the worker produces the plan
        through the private channel. A sealed admission must match the
        admitted sealed plan hash exactly, so a journal that no longer
        carries that plan is a changed intake, not a fresh one. A private
        plan that this executor sealed for the current admission also
        satisfies the fresh case after planning.
        """
        plan_reader = self.plan_reader
        plan = plan_reader()
        body = plan.plan.plan_text
        if not plan.finalized_body or plan.plan.status is not PlanDiscoveryStatus.FOUND:
            if (
                self._private_plan_sha256 is not None
                and self._private_plan_sha256 == self.attempt.plan_sha256
            ):
                return
            _require(
                isinstance(expected_body, str)
                and hashlib.sha256(expected_body.encode()).hexdigest() == self.attempt.plan_sha256,
                "fleet_finalized_plan_changed",
            )
            return
        _require(
            isinstance(body, str)
            and hashlib.sha256(body.encode()).hexdigest() == self.attempt.plan_sha256
            and expected_body == body,
            "fleet_finalized_plan_changed",
        )

    def _validate_placement(
        self, job: AgentJob, cwd: Path, deadline: float, shutdown: threading.Event
    ) -> None:
        attempt = self.attempt
        placement = _require_instance(attempt.placement, StagePlacement, "fleet_placement_required")
        _require(
            is_initial_implementation(job)
            and requires_codex_implementation_isolation(job.agent)
            and not job.model
            and not job.fallback_model
            and job.fleet_attempt == attempt
            and job.workspace is None
            and cwd.is_absolute(),
            "fleet_job_requires_new_admission",
        )
        _require(
            job.repo in {attempt.repository, attempt.repository.rsplit("/", 1)[-1]}
            and job.issue == attempt.issue,
            "fleet_job_source_mismatch",
        )
        self.validate_plan(job.prompt_kwargs.get("issue_body"))
        session_id = attempt.assignment["sessionId"]
        session = self._control("get", ("sessions", session_id), deadline, shutdown)
        _require(
            _matches(
                session,
                {
                    "schema": "hi/fleet/v1",
                    "kind": "sessions",
                    "id": session_id,
                    **placement.to_dict(),
                },
            )
            and session.get("status") in {"idle", "running", "admitted"},
            "fleet_controller_owner_mismatch",
        )
        worker = self._control("get", ("workers", placement.worker_id), deadline, shutdown)
        _require(
            _matches(
                worker,
                {
                    "schema": "hi/fleet/v1",
                    "kind": "workers",
                    "id": placement.worker_id,
                    **{
                        key: value
                        for key, value in placement.to_dict().items()
                        if key in {"poolId", "host", "allocationId", "generation"}
                    },
                },
            )
            and worker.get("status") != "draining",
            "fleet_controller_worker_mismatch",
        )

    def _read_command(self, deadline: float, shutdown: threading.Event) -> dict[str, Any]:
        attempt = self.attempt
        placement = _require_instance(attempt.placement, StagePlacement, "fleet_placement_required")
        recorded = self._control("get", ("commands", attempt.command_id), deadline, shutdown)
        expected = {
            "schema": "hi/fleet/v1",
            "commandId": attempt.command_id,
            "idempotencyKey": attempt.idempotency_key,
            "generation": placement.generation,
            "workspaceKey": placement.workspace_key,
            "baseRevision": placement.base_revision,
            "payload": {"inputRef": attempt.input_reference},
            "operation": "run-stage",
            "targetKind": "sessions",
            "targetId": attempt.assignment["sessionId"],
            "workerId": placement.worker_id,
        }
        _require(
            _matches(recorded, expected)
            and recorded.get("status") in {"pending", "accepted", "completed", "failed"},
            "fleet_reconciliation_unknown",
        )
        return recorded

    def _await_stage(self, deadline: float, shutdown: threading.Event) -> dict[str, Any]:
        while True:
            recorded = self._read_command(deadline, shutdown)
            status = recorded["status"]
            if status in _STAGE_SETTLED:
                result = _record(recorded.get("stageResult"))
                self._verify_stage(result, status, deadline, shutdown)
                return result
            _require(recorded.get("stageResult") is None, "fleet_pending_result_conflict")
            shutdown.wait(min(self.poll_interval_s, self._remaining(deadline, shutdown)))

    def _reconcile(self, deadline: float, shutdown: threading.Event) -> dict[str, Any] | None:
        """Reattach one recorded command without ever sending it again."""
        attempt = self.attempt
        try:
            recorded = self._control("get", ("commands", attempt.command_id), deadline, shutdown)
        except FleetProtocolError as exc:
            if str(exc) == "fleet_record_invalid":
                return None
            raise
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        if not recorded:
            return None
        if "status" not in recorded and "commandId" not in recorded:
            return None
        _require_instance(attempt.placement, StagePlacement, "fleet_placement_required")
        _require(
            recorded.get("status") in {"pending", "accepted", "completed", "failed"},
            "fleet_reconciliation_unknown",
        )
        # Bind every decision to the fresh record. The earlier read proves only
        # that a command exists, not that its stage result is still current.
        fresh = self._read_command(deadline, shutdown)
        status = fresh["status"]
        if status in {"pending", "accepted"}:
            return self._await_stage(deadline, shutdown)
        if status == "completed":
            result = _record(fresh.get("stageResult"))
            self._verify_stage(result, "completed", deadline, shutdown)
            return result
        raise FleetNewAdmissionRequiredError("fleet_stage_failed")

    def _dispatch_stage(
        self,
        prompt: str,
        deadline: float,
        shutdown: threading.Event,
        source_fence: FleetAttemptFence | None,
    ) -> None:
        attempt = self.attempt
        placement = _require_instance(attempt.placement, StagePlacement, "fleet_placement_required")
        private_spool = self.private_spool
        _require(private_spool is not None, "fleet_spool_required")
        private_spool = cast(Path, private_spool)
        _write_input(private_spool, attempt, prompt)
        if source_fence is not None:
            source_fence.arm()
        body = {
            "commandId": attempt.command_id,
            "idempotencyKey": attempt.idempotency_key,
            "generation": placement.generation,
            "workspaceKey": placement.workspace_key,
            "baseRevision": placement.base_revision,
            "payload": {"inputRef": attempt.input_reference},
        }
        response = self._control(
            "command",
            ("sessions", attempt.assignment["sessionId"], "run-stage", body),
            deadline,
            shutdown,
        )
        expected = {
            "schema": "hi/fleet/v1",
            **body,
            "operation": "run-stage",
            "targetKind": "sessions",
            "targetId": attempt.assignment["sessionId"],
            "workerId": placement.worker_id,
            "poolId": placement.pool_id,
            "host": placement.host,
            "allocationId": placement.allocation_id,
            "sessionId": attempt.assignment["sessionId"],
            "taskId": attempt.assignment["taskId"],
            "executionId": attempt.assignment["executionId"],
            "agentId": attempt.assignment["agentId"],
            "stage": attempt.assignment["stage"],
        }
        status = response.get("status")
        _require(
            _matches(response, expected)
            and status in {"pending", "accepted", "completed", "failed"}
            and (response.get("stageResult") is not None) == (status in _STAGE_SETTLED),
            "fleet_run_stage_receipt_mismatch",
        )

    def _verify_stage(
        self,
        result: dict[str, Any],
        status: str,
        deadline: float,
        shutdown: threading.Event,
    ) -> None:
        attempt = self.attempt
        placement = _require_instance(attempt.placement, StagePlacement, "fleet_placement_required")
        github = self.github
        _require(github is not None, "fleet_github_required")
        if github is None:
            raise FleetProtocolError("fleet_github_required")
        _require(
            set(result) == _STAGE_RECORD_FIELDS
            and result.get("sha256")
            == digest({key: value for key, value in result.items() if key != "sha256"}),
            "fleet_result_digest_mismatch",
        )
        _require(
            _matches(
                result,
                {
                    "schema": "hi/fleet/stage-result/v1",
                    "commandId": attempt.command_id,
                    "workspaceKey": placement.workspace_key,
                    "branch": attempt.branch,
                    "outcome": status,
                },
            ),
            "fleet_result_owner_mismatch",
        )
        head = result.get("headRevision")
        _require(
            isinstance(head, str) and _REVISION_RE.fullmatch(head) is not None,
            "fleet_result_owner_mismatch",
        )
        answer = result.get("answer")
        error = result.get("error")
        if status == "completed":
            _require(answer is not None and error is None, "fleet_answer_missing")
        else:
            _require(
                answer is None
                and isinstance(error, dict)
                and isinstance(error.get("message"), str)
                and bool(error["message"])
                and len(encoded(error)) <= MAX_ANSWER_BYTES,
                "fleet_provider_error_invalid",
            )
        if answer is not None:
            _require(isinstance(answer, dict), "fleet_answer_invalid")
            text = answer.get("text")
            _require(
                set(answer) == {"itemId", "text", "sha256"}
                and isinstance(answer.get("itemId"), str)
                and 0 < len(answer["itemId"]) <= 1024
                and isinstance(text, str)
                and 0 < len(text.encode()) <= MAX_ANSWER_BYTES
                and answer.get("sha256") == hashlib.sha256(text.encode()).hexdigest(),
                "fleet_answer_invalid",
            )
        self._remaining(deadline, shutdown)
        branch_head = github.gh_branch_head(attempt.branch)
        _require(
            isinstance(branch_head, str) and branch_head == head,
            "fleet_branch_mismatch",
        )
        open_prs = github.open_prs_for_branch(attempt.branch)
        _require(len(open_prs) == 1, "fleet_pull_request_missing")
        pr_number = open_prs[0][0]
        state = github.gh_pr_state(pr_number)
        _require(
            isinstance(state, dict) and state.get("baseRefOid") == placement.base_revision,
            "fleet_base_mismatch",
        )
        body = github.get_pr_body(pr_number)
        _require(
            re.search(rf"(?im)^\s*closes\s+#{attempt.issue}\s*$", body) is not None,
            "fleet_closes_line_missing",
        )
        changed = github.pr_changed_paths(pr_number)
        _require(
            isinstance(changed, tuple) and set(changed) <= set(attempt.reserved_paths),
            "fleet_changed_path_outside_reservation",
        )

    def _dispatch_local(
        self,
        prompt: str,
        deadline: float,
        shutdown: threading.Event,
        source_fence: FleetAttemptFence,
    ) -> tuple[dict[str, Any], str]:
        attempt = self.attempt
        private_spool = cast(Path, self.private_spool)
        assignment = attempt.assignment
        prompt_sha = hashlib.sha256(prompt.encode()).hexdigest()
        _write_input(private_spool, attempt, prompt)
        source_fence.arm()
        selector = {
            "schema": "hi/fleet/job/v1",
            "jobId": attempt.job_id,
            "targetId": assignment["sessionId"],
            "generation": assignment["generation"],
            "bindingDigest": attempt.binding_digest,
        }
        associated = self._private(
            {
                **selector,
                "operation": "associate-job",
                "inputCommandId": attempt.command_id,
                "inputIdempotencyKey": attempt.idempotency_key,
                "inputSha256": prompt_sha,
            },
            deadline,
            shutdown,
        )
        _require(
            _matches(
                associated,
                {"schema": "hi/fleet/job/v1", "jobId": attempt.job_id, "status": "associated"},
            )
            and associated.get("lease")
            == {"leaseId": attempt.lease_id, "bindingDigest": attempt.lease_binding_digest},
            "fleet_association_mismatch",
        )
        body = {
            "commandId": attempt.command_id,
            "idempotencyKey": attempt.idempotency_key,
            "generation": assignment["generation"],
            "payload": {"inputRef": attempt.input_reference},
        }
        response = self._control(
            "command",
            ("sessions", assignment["sessionId"], "input", body),
            deadline,
            shutdown,
        )
        expected = {
            "schema": "hi/fleet/v1",
            **body,
            "operation": "input",
            "targetKind": "sessions",
            "targetId": assignment["sessionId"],
            "workerId": assignment["workerId"],
            **{key: assignment[key] for key in _COMMAND_OWNER_FIELDS},
        }
        command = _record(response.get("command"))
        _require(
            set(command) == set(expected)
            and _matches(command, expected)
            and response.get("status") in {"pending", "accepted", "completed"},
            "fleet_input_receipt_mismatch",
        )
        return selector, prompt_sha

    def _terminal_local(
        self, selector: dict[str, Any], prompt_sha: str, deadline: float, shutdown: threading.Event
    ) -> dict[str, Any]:
        while True:
            response = self._private({**selector, "operation": "job-result"}, deadline, shutdown)
            _require(
                _matches(response, {"schema": "hi/fleet/job/v1", "jobId": self.attempt.job_id}),
                "fleet_result_identity_mismatch",
            )
            status = response.get("status")
            if status != "pending":
                if not isinstance(status, str) or status not in {"completed", "failed"}:
                    raise FleetProtocolError("fleet_result_unknown")
                result = _record(response.get("result"))
                self._verify_local(result, status, prompt_sha, deadline, shutdown)
                return result
            _require(response.get("result") is None, "fleet_pending_result_conflict")
            shutdown.wait(min(self.poll_interval_s, self._remaining(deadline, shutdown)))

    def _verify_local(
        self,
        result: dict[str, Any],
        status: str,
        prompt_sha: str,
        deadline: float,
        shutdown: threading.Event,
    ) -> None:
        attempt = self.attempt
        _require(
            result.get("sha256")
            == digest({key: value for key, value in result.items() if key != "sha256"}),
            "fleet_result_digest_mismatch",
        )
        owner = _record(result.get("owner"))
        _require(
            _matches(
                result,
                {
                    "schema": "hi/fleet/job-result/v1",
                    "jobId": attempt.job_id,
                    "bindingDigest": attempt.binding_digest,
                    "outcome": status,
                },
            )
            and set(owner) == set(attempt.owner)
            and _matches(owner, attempt.owner)
            and result.get("input")
            == {
                "commandId": attempt.command_id,
                "idempotencyKey": attempt.idempotency_key,
                "sha256": prompt_sha,
            },
            "fleet_result_owner_mismatch",
        )
        turn = result.get("providerTurnId")
        _require(isinstance(turn, str) and 0 < len(turn) <= 1024, "fleet_result_turn_invalid")
        session = self._session(deadline, shutdown)
        disposal = result.get("disposal")
        retention = result.get("providerRetention")
        retained_provider = retention is not None
        retained_fields_valid = (
            disposal is None
            and isinstance(retention, dict)
            and set(retention) == {"leaseId", "digest", "kind"}
            and retention.get("kind") == "provider-container-retained"
            and session.get("providerRetention") == retention
            and "containmentDisposal" not in session
            and session.get("providerBackgroundCleanup") == "confirmed_empty"
            and session.get("backgroundCleanup") != "confirmed_empty"
        )
        disposed_fields_valid = (
            retention is None
            and isinstance(disposal, dict)
            and set(disposal) == {"leaseId", "digest"}
            and session.get("containmentDisposal") == disposal
            and "providerRetention" not in session
            and session.get("backgroundCleanup") == "confirmed_empty"
        )
        evidence = retention if retained_provider else disposal
        _require(
            isinstance(evidence, dict)
            and evidence.get("leaseId") == attempt.lease_id
            and _sha(evidence.get("digest"))
            and (retained_fields_valid if retained_provider else disposed_fields_valid)
            and session.get("providerTurnId") == turn
            and session.get("activity") == "idle"
            and session.get("outcome") == status,
            "fleet_disposal_unconfirmed",
        )
        answer = result.get("answer")
        if answer is not None:
            _require(isinstance(answer, dict), "fleet_answer_invalid")
            text = answer.get("text")
            _require(
                set(answer) == {"itemId", "text", "sha256"}
                and isinstance(answer.get("itemId"), str)
                and 0 < len(answer["itemId"]) <= 1024
                and isinstance(text, str)
                and 0 < len(text.encode()) <= MAX_ANSWER_BYTES
                and answer.get("sha256") == hashlib.sha256(text.encode()).hexdigest(),
                "fleet_answer_invalid",
            )
        if status == "completed":
            _require(answer is not None and result.get("error") is None, "fleet_answer_missing")
        else:
            error = result.get("error")
            _require(
                isinstance(error, dict)
                and isinstance(error.get("message"), str)
                and bool(error["message"])
                and len(encoded(error)) <= MAX_ANSWER_BYTES,
                "fleet_provider_error_invalid",
            )

    def execute(
        self,
        job: AgentJob,
        cwd: Path,
        *,
        deadline_s: float,
        shutdown: threading.Event,
        source_fence: FleetAttemptFence | None = None,
    ) -> JobResult:
        """Return terminal output or a finite hold, never a second input."""
        if self.attempt.mode == MODE_PLACEMENT and self._stage_executor is not None:
            return self._execute_placement(job, deadline_s=deadline_s, shutdown=shutdown)
        return self._execute_local_source(
            job,
            cwd,
            deadline_s=deadline_s,
            shutdown=shutdown,
            source_fence=source_fence,
        )

    def _execute_placement(
        self, job: AgentJob, *, deadline_s: float, shutdown: threading.Event
    ) -> JobResult:
        """Dispatch one run-stage through fleet management and verify GitHub."""
        reserved = self._reserve_concurrency(job)
        if reserved is not None:
            return reserved
        attempt = self.attempt
        try:
            _require(
                is_initial_implementation(job)
                and requires_codex_implementation_isolation(job.agent)
                and not job.model
                and not job.fallback_model
                and job.fleet_attempt == attempt,
                "fleet_job_requires_new_admission",
            )
            _require(
                job.repo in {attempt.repository, attempt.repository.rsplit("/", 1)[-1]}
                and job.issue == attempt.issue,
                "fleet_job_source_mismatch",
            )
            self.validate_plan(job.prompt_kwargs.get("issue_body"))
            self._require_budget(deadline_s, shutdown)
            executor = cast(StageExecutor, self._stage_executor)
            placement = cast(StagePlacement, attempt.placement)
            controller = executor.controller
            _require(
                isinstance(controller, FleetStageController),
                "fleet_stage_controller_required",
            )
            controller = cast(FleetStageController, controller)
            self._await_async(controller.validate_placement(placement), deadline_s, shutdown)
            session_id = self._establish_placement_session(deadline_s, shutdown)
            prompt = job.prompt_builder(**job.prompt_kwargs)
            _require(isinstance(prompt, str) and bool(prompt), "fleet_prompt_invalid")
            prompt_body = prompt.encode("utf-8")
            reference = executor.publish_prompt(
                prompt_body, deadline_s=deadline_s, shutdown=shutdown
            )
            command = executor.build_command(
                command_id=attempt.command_id,
                idempotency_key=attempt.idempotency_key,
                stage=attempt.stage,
                repository=attempt.repository,
                issue=attempt.issue,
                placement=placement,
                prompt_reference=reference,
                prompt_sha256=digest_for_body(prompt_body),
                plan_sha256=attempt.plan_sha256,
                branch=attempt.branch,
                budgets={
                    "deadlineSeconds": int(deadline_s - self.monotonic()) or 1,
                    "testTimeoutSeconds": int(deadline_s - self.monotonic()) or 1,
                    "maxTurns": 1,
                },
            )
            outcome = executor.execute(
                command,
                deadline_s=deadline_s,
                shutdown=shutdown,
                tests_command=self._tests_command,
                target_id=session_id,
            )
            result = outcome.result
            if result.get("outcome") != "completed":
                return JobResult(
                    ok=False,
                    value=result,
                    error="fleet_stage_failed",
                    fleet_hold="new_admission_required",
                )
            pull_request = result.get("pullRequest")
            if not isinstance(pull_request, dict):
                raise FleetProtocolError("fleet_pull_request_missing")
            reader = cast(GitHubPublicationReader, self._github_reader)
            executor.verify_publication(
                command,
                result,
                reader=reader,
                reservation_paths=self._reservation_paths,
                expected_base=command["baseRevision"],
                expected_head=result["headRevision"],
                number=pull_request["number"],
                issue=attempt.issue,
            )
            value = (
                f"PR #{pull_request['number']}: {pull_request['url']} "
                f"(head {result['headRevision'][:12]}, "
                f"base {command['baseRevision'][:12]})"
            )
            return JobResult(ok=True, value=value)
        except StageProtocolError as exc:
            return JobResult(ok=False, error=str(exc), fleet_hold="reconciliation_required")
        except FleetProtocolError as exc:
            return JobResult(ok=False, error=str(exc), fleet_hold="reconciliation_required")
        except Exception as exc:
            return JobResult(
                ok=False,
                error=f"fleet_exchange_unconfirmed:{type(exc).__name__}",
                fleet_hold="reconciliation_required",
            )

    def _reserve_concurrency(self, job: AgentJob) -> JobResult | None:
        """One executor, one command: refuse a second execution."""
        with self._lock:
            if self._used:
                return JobResult(
                    ok=False,
                    error="fleet_new_admission_required",
                    fleet_hold="new_admission_required",
                )
            self._used = True
        return None

    def _require_budget(self, deadline_s: float, shutdown: threading.Event) -> None:
        _require(not shutdown.is_set(), "fleet_shutdown_requires_reconciliation")
        _require(deadline_s - self.monotonic() > 0, "fleet_deadline_requires_reconciliation")

    def _await_async(self, coroutine: Any, deadline_s: float, shutdown: threading.Event) -> Any:
        """Run one async coroutine on the caller-owned loop with a bounded wait."""
        self._require_budget(deadline_s, shutdown)
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            while True:
                timeout = min(0.1, max(0.0, deadline_s - self.monotonic()))
                if timeout <= 0:
                    raise FleetProtocolError("fleet_deadline_requires_reconciliation")
                try:
                    return future.result(timeout=timeout)
                except TimeoutError:
                    if future.done():
                        raise
        except BaseException:
            future.cancel()
            raise

    def _execute_local_source(
        self,
        job: AgentJob,
        cwd: Path,
        *,
        deadline_s: float,
        shutdown: threading.Event,
        source_fence: FleetAttemptFence | None,
    ) -> JobResult:
        """Legacy local-source route: keep the admitted workspace lease."""
        reserved = self._reserve_concurrency(job)
        if reserved is not None:
            return reserved
        try:
            if self.attempt.local_source:
                _require(source_fence is not None, "fleet_source_fence_missing")
                if source_fence is None:
                    raise FleetProtocolError("fleet_source_fence_missing")
                self._validate_local(job, cwd, deadline_s, shutdown)
                prompt = job.prompt_builder(**job.prompt_kwargs)
                _require(isinstance(prompt, str) and bool(prompt), "fleet_prompt_invalid")
                selector, prompt_sha = self._dispatch_local(
                    prompt, deadline_s, shutdown, source_fence
                )
                result = self._terminal_local(selector, prompt_sha, deadline_s, shutdown)
                source_fence.complete()
            else:
                recorded = self._reconcile(deadline_s, shutdown)
                if recorded is not None:
                    return self._complete(job, recorded)
                self._validate_placement(job, cwd, deadline_s, shutdown)
                prompt = job.prompt_builder(**job.prompt_kwargs)
                _require(isinstance(prompt, str) and bool(prompt), "fleet_prompt_invalid")
                self._dispatch_stage(prompt, deadline_s, shutdown, source_fence)
                result = self._await_stage(deadline_s, shutdown)
            return self._complete(job, result)
        except FleetNewAdmissionRequiredError:
            return JobResult(
                ok=False,
                error="fleet_provider_failed",
                fleet_hold="new_admission_required",
            )
        except FleetProtocolError as exc:
            return JobResult(ok=False, error=str(exc), fleet_hold="reconciliation_required")
        except Exception as exc:
            return JobResult(
                ok=False,
                error=f"fleet_exchange_unconfirmed:{type(exc).__name__}",
                fleet_hold="reconciliation_required",
            )

    @staticmethod
    def _complete(job: AgentJob, result: dict[str, Any]) -> JobResult:
        """Translate one verified terminal record into the caller's result form."""
        if result["outcome"] == "failed":
            return JobResult(
                ok=False,
                value=result,
                error="fleet_provider_failed",
                fleet_hold="new_admission_required",
            )
        answer = result["answer"]["text"]
        try:
            value = job.parse(answer) if job.parse is not None else answer
        except Exception:
            return JobResult(
                ok=False,
                value=result,
                error="fleet_result_parse_failed",
                fleet_hold="new_admission_required",
            )
        return JobResult(ok=True, value=value)


def validate_fleet_config(config: PipelineConfig, executor: FleetExecutor | None) -> None:
    """Require one explicit implementation run before constructing worker lanes."""
    if executor is None:
        return
    attempt = executor.attempt
    organization, repository = attempt.repository.split("/", 1)
    _require(
        config.org == organization
        and config.repos == [repository]
        and config.issues == [attempt.issue]
        and not config.prs
        and config.repo_source_factory is None
        and config.scope is None,
        "fleet_pipeline_scope_invalid",
    )
    _require(
        (config.max_workers, config.parallel_repos, config.loops) == (1, 1, 1)
        and not config.enable_learn
        and config.no_advise
        and config.run_pre_pr_tests
        and not any(
            (
                config.rebase,
                config.update_plan,
                config.force,
                config.dry_run,
                config.explicit_pr_review,
                config.rate_guard_enabled,
            )
        ),
        "fleet_pipeline_work_configuration_invalid",
    )
    codex_adapter_selected = (
        bool(config.codex_isolation_adapter)
        and config.codex_isolation_deployment_lock is not None
        and config.codex_isolation_deployment_lock_sha256 is not None
    )
    codex_selection_present = (
        bool(config.codex_isolation_adapter)
        or config.codex_isolation_deployment_lock is not None
        or config.codex_isolation_deployment_lock_sha256 is not None
    )
    provider_scope_valid = (
        codex_adapter_selected
        if codex_adapter_admission.host_requires_codex_isolation()
        else not codex_selection_present
    )
    _require(
        requires_codex_implementation_isolation(config.agent)
        and config.implementer_spec.agent in {"", config.agent}
        and not any(
            (
                config.global_spec.model or config.global_spec.thinking,
                config.planner_spec.model or config.planner_spec.thinking,
                config.plan_reviewer_spec.model or config.plan_reviewer_spec.thinking,
                config.implementer_spec.model or config.implementer_spec.thinking,
                config.implementation_reviewer_spec.model
                or config.implementation_reviewer_spec.thinking,
                config.merge_wait_spec.model or config.merge_wait_spec.thinking,
                config.drive_green_spec.model or config.drive_green_spec.thinking,
            )
        )
        and provider_scope_valid,
        "fleet_pipeline_provider_configuration_invalid",
    )
