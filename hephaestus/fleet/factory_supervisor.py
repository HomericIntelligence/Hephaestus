"""Run long-lived factory worker dispatches with leases and fresh contexts.

One supervisor serves one role queue. It claims a dispatched generation through
the Agamemnon factory API, renews the lease while an agent context runs in a
separate worker thread slot, records the resulting artifact and independent
review verdict or clarification, and fails closed on stale generations. The
NATS subscriber acknowledges a dispatch only after the terminal state is
durable in Agamemnon.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from hephaestus.fleet.factory_client import AgamemnonFactoryClient, FactoryClientError
from hephaestus.fleet.factory_contract import (
    ROLE_ARTIFACT_KINDS,
    WORK_ROLES,
    FactoryDispatch,
    json_object,
    parse_dispatch,
    parse_dispatch_subject,
    validate_artifact,
    validate_verdict,
)
from hephaestus.nats.events import NATSEvent

logger = logging.getLogger(__name__)

ProcessingOutcome = Literal["completed", "skipped", "clarification"]
_SKIP_CLAIM_CODES = frozenset(
    {
        "claim_leased",
        "stale_generation",
        "claim_inactive",
        "role_mismatch",
        "admission_not_dispatched",
        "label_projection_pending",
        "clarification_pending",
        "task_not_found",
    }
)
_LEASE_LOST_CODES = frozenset(
    {
        "stale_generation",
        "claim_inactive",
        "claim_expired",
        "claim_lease_mismatch",
        "claim_owner_mismatch",
        "clarification_pending",
    }
)
_TERMINAL_CODES = _SKIP_CLAIM_CODES | _LEASE_LOST_CODES
_WORKER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_FINDINGS_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/?#=&%-]{0,255}")
_MERGED_SHA = re.compile(r"[0-9a-f]{7,64}")
_QUESTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")
_ROLE_DEFAULT_SCOPE: dict[str, str] = {
    "research": "requirements",
    "plan": "plan",
    "implementation": "implementation",
    "drive-green": "implementation",
}
_SCOPE_OWNER_ROLE: dict[str, str] = {
    "implementation": "implementation",
    "plan": "plan",
    "requirements": "research",
}
_SCOPE_REQUEST_STAGE: dict[str, str] = {
    "implementation": "state:implementation-no-go",
    "plan": "state:plan-no-go",
    "requirements": "state:research-no-go",
}


class FactoryWorkerError(RuntimeError):
    """Report one worker failure that prevents a durable terminal result.

    Attributes:
        code: Stable bounded failure code suitable for logs and metrics.

    """

    def __init__(self, code: str) -> None:
        """Keep only the bounded failure code."""
        super().__init__(code)
        self.code = code


class _LeaseLostError(Exception):
    """Signal that the task moved beyond this worker's claim."""


class FactoryStageRunner(Protocol):
    """Execute one stage or independent review in a fresh agent context."""

    def run_stage(self, context: StageContext) -> StageResult:
        """Produce the role artifact or request clarification."""

    def run_review(self, context: ReviewContext) -> ReviewResult:
        """Review the artifact in a fresh independent context."""

    def run_drive_green(self, context: DriveGreenContext) -> DriveGreenResult:
        """Validate and merge the approved pull request."""


@dataclass(frozen=True)
class ClarificationRequest:
    """A worker request to pause dependent work on one question.

    Attributes:
        question: Concise question text for the GitHub issue and Fleet.
        options: Optional answer choices shown to the operator.
        question_id: Optional stable question identifier; a deterministic
            identifier is derived when omitted.

    """

    question: str
    options: tuple[str, ...] = ()
    question_id: str | None = None


@dataclass(frozen=True)
class StageContext:
    """All inputs for one fresh stage attempt context."""

    dispatch: FactoryDispatch
    task: Mapping[str, object]
    workspace: Path
    session_id: str
    agent_id: str
    author_id: str
    role: str


@dataclass(frozen=True)
class StageResult:
    """Stage artifact or clarification request returned by a stage handler."""

    artifact_kind: str | None = None
    artifact: str | None = None
    clarification: ClarificationRequest | None = None
    pr_number: int | None = None


@dataclass(frozen=True)
class ReviewContext:
    """All inputs for one fresh independent review context."""

    dispatch: FactoryDispatch
    task: Mapping[str, object]
    workspace: Path
    session_id: str
    reviewer_id: str
    author_id: str
    artifact_kind: str
    artifact: str


@dataclass(frozen=True)
class ReviewResult:
    """Independent verdict or clarification request from a review handler.

    Attributes:
        verdict: Verdict kind, or ``None`` when the review asked a question.
        findings_ref: Durable reference to the review findings.
        findings: Optional structured findings object.
        scope: Finding scope (``implementation``, ``plan``, or
            ``requirements``). An upstream scope routes rework by WorkRequest.
        clarification: Optional clarification request.

    """

    verdict: str | None = None
    findings_ref: str | None = None
    findings: dict[str, object] | None = None
    scope: str | None = None
    clarification: ClarificationRequest | None = None


@dataclass(frozen=True)
class DriveGreenContext:
    """All inputs for one drive-green attempt context."""

    dispatch: FactoryDispatch
    task: Mapping[str, object]
    workspace: Path
    session_id: str
    reviewer_id: str
    artifact: str


@dataclass(frozen=True)
class DriveGreenResult:
    """Merged delivery receipt, no-go findings, or clarification request."""

    merged_sha: str | None = None
    findings_ref: str | None = None
    findings: dict[str, object] | None = None
    scope: str | None = None
    clarification: ClarificationRequest | None = None
    changed_paths: tuple[str, ...] = ()
    model_escalated: bool = False
    human_approved: bool = False
    pr_number: int | None = None


class _LeaseHeartbeat:
    """Renew one Agamemnon worker lease until the attempt completes."""

    def __init__(
        self,
        client: AgamemnonFactoryClient,
        *,
        task_id: str,
        generation: int,
        lease_id: str,
        worker_id: str,
        interval: float,
    ) -> None:
        self._client = client
        self._task_id = task_id
        self._generation = generation
        self._lease_id = lease_id
        self._worker_id = worker_id
        self._interval = interval
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="factory-worker-heartbeat", daemon=True
        )

    @property
    def lost(self) -> bool:
        """Return whether the server rejected further lease ownership."""
        return self._lost.is_set()

    def start(self) -> None:
        """Start the background heartbeat thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop the heartbeat thread and wait for one bounded join."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                logger.warning("factory heartbeat thread did not stop promptly")

    def check(self) -> None:
        """Raise when the lease was lost while the agent context ran."""
        if self.lost:
            raise _LeaseLostError

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._client.heartbeat(
                    self._task_id,
                    generation=self._generation,
                    lease_id=self._lease_id,
                    worker_id=self._worker_id,
                )
            except FactoryClientError as error:
                if error.code in _LEASE_LOST_CODES:
                    self._lost.set()
                    logger.warning("factory worker lease lost: %s", error.code)
                    return
                logger.warning("factory worker heartbeat failed: %s", error.code)
            except Exception as error:
                logger.warning("factory worker heartbeat failed: %s", type(error).__name__)


class FactoryWorkerSupervisor:
    """Claim and process factory dispatches for one role pool."""

    def __init__(
        self,
        *,
        client: AgamemnonFactoryClient,
        runner: FactoryStageRunner,
        worker_id: str,
        role: str,
        workspace_root: Path,
        lease_seconds: int = 300,
        heartbeat_interval: float | None = None,
        uuid_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
    ) -> None:
        """Bind one role supervisor without claiming work or starting threads.

        Args:
            client: Agamemnon factory API client.
            runner: Fresh-context stage and review executor.
            worker_id: Bounded worker identity recorded on claims.
            role: One role from :data:`WORK_ROLES`.
            workspace_root: Directory holding per-task workspaces.
            lease_seconds: Agamemnon claim lease duration in seconds.
            heartbeat_interval: Lease renewal interval; defaults to one third
                of the lease.
            uuid_factory: Fresh identifier source for session and question IDs.

        Raises:
            ValueError: If identity, role, lease, or workspace inputs are invalid.

        """
        if role not in WORK_ROLES:
            raise ValueError("invalid factory role")
        if _WORKER_ID.fullmatch(worker_id) is None:
            raise ValueError("invalid factory worker identity")
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("invalid factory lease seconds")
        interval = heartbeat_interval if heartbeat_interval is not None else lease_seconds / 3
        if interval <= 0:
            raise ValueError("invalid factory heartbeat interval")
        self._client = client
        self._runner = runner
        self._worker_id = worker_id
        self._role = role
        self._workspace_root = workspace_root
        self._lease_seconds = lease_seconds
        self._heartbeat_interval = interval
        self._uuid = uuid_factory

    def handle_event(self, event: NATSEvent) -> None:
        """Process one NATS delivery for this role pool.

        Malformed payloads raise so the subscriber records a failure and
        applies its bounded retry policy. Messages for another role are ignored.

        Args:
            event: Decoded JetStream event.

        """
        try:
            role, task_id = parse_dispatch_subject(event.subject)
        except ValueError:
            logger.warning("ignoring non-factory subject")
            return
        if role != self._role:
            return
        dispatch = parse_dispatch(event.data, expected_role=self._role, expected_task_id=task_id)
        outcome = self.process_dispatch(dispatch)
        logger.info(
            "factory dispatch processed: task=%s generation=%d outcome=%s",
            dispatch.task_id,
            dispatch.generation,
            outcome,
        )

    def process_dispatch(self, dispatch: FactoryDispatch) -> ProcessingOutcome:
        """Claim and execute one validated dispatch through its terminal result.

        Args:
            dispatch: Validated factory dispatch.

        Returns:
            ``completed`` after a durable artifact, verdict, merge receipt, or
            clarification; ``skipped`` when another worker owns the claim or the
            task moved on.

        Raises:
            FactoryWorkerError: If the attempt failed before a terminal result.

        """
        session_id = self._session_id("stage", dispatch)
        task, lease_id = self._claim(dispatch, session_id)
        if task is None or lease_id is None:
            return "skipped"
        heartbeat = _LeaseHeartbeat(
            self._client,
            task_id=dispatch.task_id,
            generation=dispatch.generation,
            lease_id=lease_id,
            worker_id=self._worker_id,
            interval=self._heartbeat_interval,
        )
        heartbeat.start()
        try:
            workspace = self._workspace(dispatch.task_id)
            if dispatch.role == "drive-green":
                return self._run_drive_green(
                    dispatch, task, lease_id, workspace, session_id, heartbeat
                )
            return self._run_stage_and_review(
                dispatch, task, lease_id, workspace, session_id, heartbeat
            )
        except _LeaseLostError:
            return "skipped"
        except FactoryWorkerError as error:
            self._release_best_effort(dispatch, lease_id, error.code)
            raise
        except Exception as error:
            code = getattr(error, "code", None)
            if not isinstance(code, str) or _WORKER_ID.fullmatch(code) is None:
                code = "worker_exception"
            logger.warning(
                "factory worker attempt failed: task=%s type=%s code=%s",
                dispatch.task_id,
                type(error).__name__,
                code,
            )
            self._release_best_effort(dispatch, lease_id, code)
            raise FactoryWorkerError(code) from error
        finally:
            heartbeat.stop()

    def _claim(
        self, dispatch: FactoryDispatch, session_id: str
    ) -> tuple[dict[str, object] | None, str | None]:
        agent_id = f"{self._worker_id}-{self._role}"
        try:
            task = self._client.claim(
                dispatch.task_id,
                generation=dispatch.generation,
                role=dispatch.role,
                agent_id=agent_id,
                worker_id=self._worker_id,
                session_id=session_id,
                lease_seconds=self._lease_seconds,
            )
        except FactoryClientError as error:
            if error.code in _SKIP_CLAIM_CODES:
                logger.info("factory claim skipped: task=%s code=%s", dispatch.task_id, error.code)
                return None, None
            raise FactoryWorkerError(error.code) from error
        claim = task.get("claim")
        if not isinstance(claim, dict):
            raise FactoryWorkerError("claim_missing")
        lease_id = claim.get("leaseId")
        if not isinstance(lease_id, str) or not lease_id:
            raise FactoryWorkerError("claim_missing_lease")
        return task, lease_id

    def _workspace(self, task_id: str) -> Path:
        workspace = self._workspace_root / task_id
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        return workspace

    def _session_id(self, phase: str, dispatch: FactoryDispatch) -> str:
        return (
            f"{self._worker_id}-{phase}-{dispatch.task_id}"
            f"-g{dispatch.generation}-a{dispatch.attempt}-{self._uuid()[:8]}"
        )

    def _run_stage_and_review(
        self,
        dispatch: FactoryDispatch,
        task: dict[str, object],
        lease_id: str,
        workspace: Path,
        session_id: str,
        heartbeat: _LeaseHeartbeat,
    ) -> ProcessingOutcome:
        stage = StageContext(
            dispatch=dispatch,
            task=task,
            workspace=workspace,
            session_id=session_id,
            agent_id=f"{self._worker_id}-{self._role}",
            author_id=f"{self._worker_id}:{session_id}",
            role=self._role,
        )
        result = self._runner.run_stage(stage)
        if result.clarification is not None:
            return self._ask_clarification(dispatch, lease_id, result.clarification)
        if result.artifact_kind is None or result.artifact is None:
            raise FactoryWorkerError("missing_stage_artifact")
        try:
            validate_artifact(self._role, result.artifact_kind, result.artifact)
        except ValueError as error:
            raise FactoryWorkerError("invalid_stage_artifact") from error
        heartbeat.check()
        self._record_artifact(
            dispatch, lease_id, result.artifact_kind, result.artifact, result.pr_number
        )
        heartbeat.check()

        review_session = self._session_id("review", dispatch)
        review = ReviewContext(
            dispatch=dispatch,
            task=task,
            workspace=workspace,
            session_id=review_session,
            reviewer_id=f"{self._worker_id}:{review_session}",
            author_id=stage.author_id,
            artifact_kind=result.artifact_kind,
            artifact=result.artifact,
        )
        outcome = self._runner.run_review(review)
        if outcome.clarification is not None and outcome.verdict is not None:
            raise FactoryWorkerError("ambiguous_review_result")
        if outcome.clarification is not None:
            return self._ask_clarification(dispatch, lease_id, outcome.clarification)
        if outcome.verdict is None:
            raise FactoryWorkerError("missing_review_verdict")
        self._submit_review_outcome(dispatch, lease_id, review, outcome)
        return "completed"

    def _run_drive_green(
        self,
        dispatch: FactoryDispatch,
        task: dict[str, object],
        lease_id: str,
        workspace: Path,
        session_id: str,
        heartbeat: _LeaseHeartbeat,
    ) -> ProcessingOutcome:
        context = DriveGreenContext(
            dispatch=dispatch,
            task=task,
            workspace=workspace,
            session_id=session_id,
            reviewer_id=f"{self._worker_id}:{session_id}",
            artifact=dispatch.artifact,
        )
        result = self._runner.run_drive_green(context)
        if result.clarification is not None:
            return self._ask_clarification(dispatch, lease_id, result.clarification)
        outcomes = int(result.merged_sha is not None) + int(result.findings_ref is not None)
        if outcomes != 1:
            raise FactoryWorkerError("invalid_drive_green_result")
        heartbeat.check()
        if result.findings_ref is not None:
            review = ReviewContext(
                dispatch=dispatch,
                task=task,
                workspace=workspace,
                session_id=session_id,
                reviewer_id=context.reviewer_id,
                author_id=self._implementation_author(task),
                artifact_kind=ROLE_ARTIFACT_KINDS[self._role],
                artifact=dispatch.artifact,
            )
            outcome = ReviewResult(
                verdict="implementation-no-go",
                findings_ref=result.findings_ref,
                findings=result.findings,
                scope=result.scope,
            )
            self._submit_review_outcome(dispatch, lease_id, review, outcome)
            return "completed"
        if (
            not isinstance(result.merged_sha, str)
            or _MERGED_SHA.fullmatch(result.merged_sha) is None
            or type(result.pr_number) is not int
            or result.pr_number < 1
        ):
            raise FactoryWorkerError("invalid_merge_receipt")
        try:
            self._client.record_merge_receipt(
                dispatch.task_id,
                generation=dispatch.generation,
                lease_id=lease_id,
                worker_id=self._worker_id,
                merged_sha=result.merged_sha,
                pr_head=dispatch.artifact,
                pr_number=result.pr_number,
                changed_paths=result.changed_paths,
                model_escalated=result.model_escalated,
                human_approved=result.human_approved,
            )
        except FactoryClientError as error:
            if error.code in _TERMINAL_CODES:
                raise _LeaseLostError from error
            raise FactoryWorkerError(error.code) from error
        return "completed"

    def _record_artifact(
        self,
        dispatch: FactoryDispatch,
        lease_id: str,
        kind: str,
        artifact: str,
        pr_number: int | None = None,
    ) -> None:
        try:
            if pr_number is None:
                self._client.record_artifact(
                    dispatch.task_id,
                    generation=dispatch.generation,
                    lease_id=lease_id,
                    worker_id=self._worker_id,
                    artifact_kind=kind,
                    artifact=artifact,
                )
            else:
                self._client.record_artifact(
                    dispatch.task_id,
                    generation=dispatch.generation,
                    lease_id=lease_id,
                    worker_id=self._worker_id,
                    artifact_kind=kind,
                    artifact=artifact,
                    pr_number=pr_number,
                )
        except FactoryClientError as error:
            if error.code in _TERMINAL_CODES:
                raise _LeaseLostError from error
            raise FactoryWorkerError(error.code) from error

    def _validate_review_outcome(
        self, outcome: ReviewResult
    ) -> tuple[str, str | None, dict[str, object] | None]:
        verdict = outcome.verdict
        if verdict is None:
            raise FactoryWorkerError("missing_review_verdict")
        try:
            validate_verdict(self._role, verdict)
        except ValueError as error:
            raise FactoryWorkerError("invalid_review_verdict") from error
        findings_ref = outcome.findings_ref
        if verdict.endswith("-no-go"):
            if findings_ref is None or _FINDINGS_REF.fullmatch(findings_ref) is None:
                raise FactoryWorkerError("missing_findings")
        elif findings_ref is not None and _FINDINGS_REF.fullmatch(findings_ref) is None:
            raise FactoryWorkerError("invalid_findings_ref")
        bounded_findings = None
        if outcome.findings is not None:
            try:
                bounded_findings = json_object(outcome.findings)
            except ValueError as error:
                raise FactoryWorkerError("invalid_findings") from error
        return verdict, findings_ref, bounded_findings

    def _submit_review_outcome(
        self,
        dispatch: FactoryDispatch,
        lease_id: str,
        review: ReviewContext,
        outcome: ReviewResult,
    ) -> None:
        verdict, findings_ref, bounded_findings = self._validate_review_outcome(outcome)
        if not verdict.endswith("-no-go"):
            if outcome.scope is not None:
                raise FactoryWorkerError("invalid_review_scope")
            self._record_review_verdict(
                dispatch, lease_id, review, verdict, findings_ref, bounded_findings
            )
            return
        owner_role = "implementation" if self._role == "drive-green" else self._role
        target_scope = outcome.scope or _ROLE_DEFAULT_SCOPE[self._role]
        target_role = _SCOPE_OWNER_ROLE.get(target_scope)
        if target_role is None:
            raise FactoryWorkerError("invalid_review_scope")
        if target_role == owner_role:
            self._record_review_verdict(
                dispatch, lease_id, review, verdict, findings_ref, bounded_findings
            )
            return
        if findings_ref is None:
            raise FactoryWorkerError("missing_findings")
        self._submit_rework_request(
            dispatch, lease_id, review, target_scope, findings_ref, bounded_findings
        )

    def _submit_rework_request(
        self,
        dispatch: FactoryDispatch,
        lease_id: str,
        review: ReviewContext,
        scope: str,
        findings_ref: str,
        findings: dict[str, object] | None,
    ) -> None:
        digest = hashlib.sha256(f"{review.artifact}:{findings_ref}:{scope}".encode()).hexdigest()[
            :12
        ]
        request_id = f"rework-{dispatch.task_id}-g{dispatch.generation}-{scope}-{digest}"
        requested_role = _SCOPE_OWNER_ROLE[scope]
        body: dict[str, object] = {
            "id": request_id,
            "type": "rework",
            "repository": dispatch.repository,
            "issue": dispatch.issue,
            "parentTask": dispatch.task_id,
            "attemptGeneration": str(dispatch.generation),
            "requester": review.reviewer_id,
            "requesterRole": self._role,
            "requesterSession": review.session_id,
            "requesterWorker": self._worker_id,
            "leaseId": lease_id,
            "requestedStage": _SCOPE_REQUEST_STAGE[scope],
            "requestedRole": requested_role,
            "scope": scope,
            "requestedBudget": 1,
            "artifact": review.artifact,
            "findingsRef": findings_ref,
            "causationId": dispatch.outbox_id,
            "correlationId": dispatch.task_id,
        }
        if findings is not None:
            body["findings"] = findings
        try:
            self._client.submit_work_request(dispatch.task_id, body)
        except FactoryClientError as error:
            if error.code in _TERMINAL_CODES:
                raise _LeaseLostError from error
            raise FactoryWorkerError(error.code) from error

    def _record_review_verdict(
        self,
        dispatch: FactoryDispatch,
        lease_id: str,
        review: ReviewContext,
        verdict: str,
        findings_ref: str | None,
        findings: dict[str, object] | None,
    ) -> None:
        verdict_digest = hashlib.sha256(
            f"{dispatch.task_id}:{dispatch.generation}:{verdict}:{review.artifact}".encode()
        ).hexdigest()[:32]
        verdict_id = f"verdict-{verdict_digest}"
        try:
            self._client.record_verdict(
                dispatch.task_id,
                generation=dispatch.generation,
                lease_id=lease_id,
                worker_id=self._worker_id,
                verdict_id=verdict_id,
                kind=verdict,
                artifact=review.artifact,
                reviewer=review.reviewer_id,
                author=review.author_id,
                findings_ref=findings_ref,
                findings=findings,
            )
        except FactoryClientError as error:
            if error.code in _TERMINAL_CODES:
                raise _LeaseLostError from error
            raise FactoryWorkerError(error.code) from error

    @staticmethod
    def _implementation_author(task: Mapping[str, object]) -> str:
        verdicts = task.get("verdicts")
        if isinstance(verdicts, list):
            for item in reversed(verdicts):
                if (
                    isinstance(item, dict)
                    and item.get("kind") == "implementation-go"
                    and isinstance(item.get("author"), str)
                    and item["author"]
                ):
                    return str(item["author"])
        return "implementation"

    def _ask_clarification(
        self, dispatch: FactoryDispatch, lease_id: str, request: ClarificationRequest
    ) -> ProcessingOutcome:
        question = request.question.strip()
        if not 1 <= len(question) <= 4096:
            raise FactoryWorkerError("invalid_clarification_request")
        if len(request.options) > 16 or any(
            not isinstance(option, str) or not 1 <= len(option) <= 256 for option in request.options
        ):
            raise FactoryWorkerError("invalid_clarification_request")
        question_id = request.question_id or (
            f"Q-{dispatch.task_id}-g{dispatch.generation}-{dispatch.role}"
        )
        if _QUESTION_ID.fullmatch(question_id) is None:
            raise FactoryWorkerError("invalid_clarification_request")
        scope_revision = self._scope_revision(dispatch, question_id)
        try:
            self._client.ask_clarification(
                dispatch.task_id,
                generation=dispatch.generation,
                lease_id=lease_id,
                worker_id=self._worker_id,
                question_id=question_id,
                scope_revision=scope_revision,
                question=question,
                options=request.options,
            )
        except FactoryClientError as error:
            if error.code in _TERMINAL_CODES:
                raise _LeaseLostError from error
            raise FactoryWorkerError(error.code) from error
        return "clarification"

    @staticmethod
    def _scope_revision(dispatch: FactoryDispatch, question_id: str) -> str:
        payload = json.dumps(
            {
                "taskId": dispatch.task_id,
                "generation": dispatch.generation,
                "role": dispatch.role,
                "artifact": dispatch.artifact,
                "questionId": question_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _release_best_effort(self, dispatch: FactoryDispatch, lease_id: str, reason: str) -> None:
        try:
            self._client.release(
                dispatch.task_id,
                generation=dispatch.generation,
                lease_id=lease_id,
                worker_id=self._worker_id,
                reason=reason,
            )
        except FactoryClientError as error:
            logger.warning(
                "factory claim release failed: task=%s code=%s", dispatch.task_id, error.code
            )


__all__ = [
    "ClarificationRequest",
    "DriveGreenContext",
    "DriveGreenResult",
    "FactoryStageRunner",
    "FactoryWorkerError",
    "FactoryWorkerSupervisor",
    "ProcessingOutcome",
    "ReviewContext",
    "ReviewResult",
    "StageContext",
    "StageResult",
]
