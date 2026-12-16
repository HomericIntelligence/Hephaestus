"""Execute admitted Fleet commands with one private Codex runtime."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hephaestus.fleet.attachment import binding_digest
from hephaestus.fleet.containment import (
    AGENT_ENVIRONMENT,
    CONTAINER_WORKSPACE,
    TOOL_ENVIRONMENT,
    ContainedExecSupervisor,
    ContainerToolchain,
    container_environment,
)
from hephaestus.fleet.environments import EnvironmentRegistry
from hephaestus.fleet.isolation import (
    require_execution_platform,
    shell_environment_policy,
    validate_worker_storage,
)
from hephaestus.fleet.job_results import (
    FleetJobResults,
    digest,
    owner_identity,
    validate_request,
)
from hephaestus.fleet.journal import WorkerJournal as WorkerJournal, result_for
from hephaestus.fleet.provider import (
    LIVE_ACTIVITY_METHODS,
    CodexAppServer,
    ProviderError,
)
from hephaestus.fleet.session_output import retain_command
from hephaestus.utils.subprocess_registry import (
    process_running,
    process_start_time,
    stop_process_group,
)

_REQUESTS = {
    "item/commandExecution/requestApproval": "waiting_approval",
    "item/fileChange/requestApproval": "waiting_approval",
    "item/tool/requestUserInput": "waiting_input",
}
_TOOLS = {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "webSearch"}
_ACTIVITY_REFRESH_SECONDS = 5.0
_PENDING_REQUEST_MAX_RECORDS = 256
_PENDING_REQUEST_MAX_BYTES = 4 * 1024 * 1024
_SESSION_OPERATIONS = frozenset({"start", "input", "respond", "interrupt", "cancel", "resume"})


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("invalid_identity")
    return value


def _assignment_payload(command: dict[str, Any]) -> dict[str, Any]:
    payload = dict(command["payload"])
    for key in ("workspace", "agentId", "taskId", "sessionId", "executionId", "stage", "issueRefs"):
        if key in command:
            if key in payload and payload[key] != command[key]:
                raise ValueError("assignment_conflict")
            payload[key] = command[key]
    if payload.get("sessionId", command["targetId"]) != command["targetId"]:
        raise ValueError("assignment_conflict")
    return payload


def _reserved(session: dict[str, Any]) -> bool:
    return bool(session.get("admissionReserved", not session.get("released", False)))


def _current_turn(session: dict[str, Any], turn_id: Any) -> bool:
    return (
        isinstance(turn_id, str)
        and turn_id == session.get("providerTurnId")
        and session.get("outcome") is None
        and session["activity"] not in {"idle", "disconnected", "unknown"}
    )


class FleetWorker:
    """Bind controller assignments to independent conversations and workspaces."""

    def __init__(
        self,
        *,
        state_dir: Path,
        workspace_root: Path,
        codex_home: Path,
        worker_id: str,
        pool_id: str,
        host_id: str,
        generation: int,
        capacity: int,
        allocation_id: str | None = None,
        provider_command: list[str] | None = None,
        environment_registry: EnvironmentRegistry | None = None,
        containment_supervisor: ContainedExecSupervisor | None = None,
    ) -> None:
        """Open private receipts without starting a provider or admitting work."""
        if type(generation) is not int or generation < 1 or not 1 <= capacity <= 24:
            raise ValueError("invalid_worker_budget")
        self.workspace_root = workspace_root.resolve(strict=True)
        self.codex_home = codex_home.resolve(strict=True)
        if codex_home.is_symlink() or self.codex_home.stat().st_mode & 0o077:
            raise ValueError("codex_home_must_be_private")
        self.generation = generation
        self.capacity = capacity
        self.identity = {
            "workerId": _text(worker_id),
            "poolId": _text(pool_id),
            "hostId": _text(host_id),
            "allocationId": allocation_id,
            "generation": generation,
        }
        self.stage_channel: Any = None
        self.provider = CodexAppServer(provider_command or ["codex"], self.codex_home)
        self.provider_container = False
        self.environment_registry = environment_registry
        self.containment_supervisor = containment_supervisor
        self.toolchain: ContainerToolchain | None = None
        self.pending: dict[str | int, dict[str, Any]] = {}
        self._pending_bytes = 0
        self._pending_sizes: dict[str | int, int] = {}
        self.activity_clock: Callable[[], float] = time.monotonic
        self.storage_guard: Callable[[], None] = lambda: validate_worker_storage(
            self.codex_home, self.journal.directory, self.workspace_root
        )
        self.execution_guard: Callable[[dict[str, Any], bool], None] = self._require_execution
        self._activity_emitted: dict[str, float] = {}
        self._closed = False
        self._provider_attempted = False
        self.journal = WorkerJournal(state_dir)
        self.jobs = FleetJobResults(self.journal)

    def _job_lease(self, session: dict[str, Any]) -> dict[str, Any]:
        """Require a current contained lease for private pipeline association."""
        registry, owner = self.environment_registry, self.containment_supervisor
        if registry is None or owner is None:
            raise ValueError("pipeline_containment_required")
        lease = registry.lease_for(session)
        if lease.lease_id is None:
            raise ValueError("pipeline_containment_required")
        with owner.operation_lock:
            retained = owner.inspect(lease.lease_id)
            if binding_digest(retained) != lease.binding_digest:
                raise ValueError("environment_binding_mismatch")
        return {"leaseId": lease.lease_id, "bindingDigest": lease.binding_digest}

    def associate_job(self, message: dict[str, Any]) -> dict[str, Any]:
        """Associate one already admitted session without dispatching work."""
        validate_request(message, "associate-job")
        session = self.journal.sessions.get(message["targetId"])
        if session is None or self.journal.draining:
            raise ValueError("job_session_not_ready")
        return self.jobs.associate(message, session, self._job_lease(session))

    def _complete_job(self, session: dict[str, Any], turn: dict[str, Any]) -> bool:
        """Return a private terminal result after the owned container is disposed."""
        job = self.jobs.for_session(session["sessionId"])
        if job is None:
            return False
        if job["phase"] == "associated" and job["providerTurnId"] is None:
            return True
        if job["result"] is not None:
            if job["terminalSha256"] != digest(turn):
                self.jobs.unknown(job, "job_terminal_conflict")
                session["outcome"] = None
                self._activity(session, "unknown", "job_terminal_conflict")
            return True
        if turn.get("status") == "interrupted":
            self.jobs.unknown(job, "job_interrupted")
            return False
        reason = "job_terminal_unconfirmed"
        try:
            if (
                job["owner"] != owner_identity(session)
                or job["providerTurnId"] != turn.get("id")
                or job["lease"] != self._job_lease(session)
            ):
                raise ValueError("job_owner_mismatch")
            if turn.get("status") not in {"completed", "failed"}:
                raise ValueError("job_terminal_unconfirmed")
            self._confirm_job_disposal(session)
            self.jobs.complete(
                job,
                session.get("containmentDisposal"),
                turn,
                retention=session.get("providerRetention"),
            )
            current = self.journal.jobs[job["jobId"]]
            if current["result"] is not None:
                session["outcome"] = turn["status"]
                self._activity(session, "idle", "pipeline_result_ready", outcome=turn["status"])
                return True
            reason = current.get("error", reason)
        except ValueError as error:
            reason = str(error)
        except ProviderError:
            reason = "provider_terminal_unconfirmed"
        except (KeyError, TypeError):
            reason = "job_owner_mismatch"
        self.jobs.unknown(self.journal.jobs[job["jobId"]], reason)
        session["outcome"] = None
        self._activity(session, "unknown", reason)
        return True

    def _confirm_job_disposal(self, session: dict[str, Any]) -> None:
        """Confirm provider idle state before cleanup and container disposition."""
        observed = self.provider.request(
            "thread/read", {"threadId": session["providerThreadId"], "includeTurns": False}
        ).get("thread", {})
        if (
            observed.get("id") != session["providerThreadId"]
            or observed.get("status", {}).get("type") != "idle"
        ):
            raise ValueError("provider_not_confirmed_idle")
        if not self._clean_background_terminals(session):
            raise ValueError("background_cleanup_unconfirmed")
        if self.provider_container:
            self._confirm_provider_container_retention(session)
            return
        if not self._confirm_contained_disposal(session):
            raise ValueError("container_disposal_unconfirmed")

    def _confirm_provider_container_retention(self, session: dict[str, Any]) -> None:
        """Record a live provider container as retained instead of disposed."""
        if self.environment_registry is None:
            raise ValueError("containment_supervisor_required")
        lease = self.environment_registry.lease_for(session)
        owner = self.containment_supervisor
        if owner is None or lease.lease_id is None:
            raise ValueError("containment_supervisor_required")
        with owner.operation_lock:
            retained = owner.inspect(lease.lease_id)
            if binding_digest(retained) != lease.binding_digest:
                raise ValueError("environment_binding_mismatch")
            if (
                retained["phase"] not in {"created", "active"}
                or retained.get("disposal") is not None
            ):
                raise ValueError("provider_container_not_retained")
        session["providerRetention"] = {
            "leaseId": lease.lease_id,
            "digest": lease.binding_digest,
            "kind": "provider-container-retained",
        }
        self.journal.append("session", session)

    def preflight(self) -> None:
        """Check retained ownership before creating runtime resources.

        A ``SIGKILL`` of the worker skips ``Provider.close()``, so a tool
        descendant can stay in the retained provider group after its leader
        exits. Stop that group before a new provider can use the workspace.
        """
        self.storage_guard()
        if self.journal.generation not in {0, self.generation}:
            raise RuntimeError("generation_change_requires_reconciliation")
        if self.journal.runtime_uncertain:
            raise RuntimeError("prior_provider_cleanup_requires_reconciliation")
        pid = self.journal.runtime_pid
        if pid is None:
            return
        recorded_start = self.journal.runtime_start_time
        current_start = process_start_time(pid)
        if (
            recorded_start is not None
            and current_start is not None
            and current_start != recorded_start
        ):
            # The journal ID now names a different process. A signal to its
            # group would hit a process that this worker does not own.
            raise RuntimeError("prior_provider_pid_reused")
        if process_running(pid):
            raise RuntimeError("prior_provider_may_be_running")
        if not stop_process_group(pid):
            raise RuntimeError("prior_provider_may_be_running")

    def start(self) -> None:
        """Fence prior processes before acquiring a new provider runtime."""
        self.preflight()
        self.journal.append("generation", {"generation": self.generation})
        if self.environment_registry is not None:
            self.environment_registry.write_configuration()
        self.journal.append("runtime", {"pid": None, "uncertain": True})
        self._provider_attempted = True
        self.provider.start()
        process = self.provider.process
        if process is None:
            raise ProviderError("provider_not_started")
        version = self.provider.version
        if not isinstance(version, str) or not version:
            raise ProviderError("provider_version_unavailable")
        # Persist the measured version before any turn so offline export does
        # not need to start the provider or read its installation.
        self.journal.append("provider", {"name": "codex", "version": version})
        self.journal.append(
            "runtime",
            {"pid": process.pid, "startTime": process_start_time(process.pid)},
        )
        for session in list(self.journal.sessions.values()):
            if not session.get("released", False):
                self._activity(session, "disconnected", "restart_requires_resume")

    def _validate(self, command: dict[str, Any]) -> None:
        if command.get("schema") != "hi/fleet/v1":
            raise ValueError("unsupported_schema")
        for key in ("commandId", "idempotencyKey", "targetId", "operation"):
            _text(command.get(key))
        if command.get("workerId") != self.identity["workerId"]:
            raise ValueError("wrong_worker")
        if type(command.get("generation")) is not int or command["generation"] != self.generation:
            raise ValueError("stale_generation")
        if command.get("targetKind") not in {"sessions", "workers"}:
            raise ValueError("unsupported_target_kind")
        operation = command.get("operation")
        if (operation == "drain" and command["targetKind"] != "workers") or (
            operation in _SESSION_OPERATIONS and command["targetKind"] != "sessions"
        ):
            raise ValueError("wrong_target_kind")
        if not isinstance(command.get("payload"), dict):
            raise ValueError("invalid_payload")

    def handle(self, command: dict[str, Any]) -> dict[str, Any]:
        """Apply an admitted, idempotent command and return its durable receipt."""
        intent_created = False
        try:
            self._validate(command)
            self.poll()
            existing = self.journal.begin(command)
            if existing is not None:
                return existing
            intent_created = True
            result = self._execute(command)
        except ValueError as error:
            result = result_for(command, "failed", error=str(error))
        except ProviderError:
            result = result_for(command, "failed", error="provider_uncertain")
            for session in list(self.journal.sessions.values()):
                self._activity(session, "unknown", "provider_uncertain")
        if intent_created:
            self.journal.complete(command, result)
        return result

    def run_stage(
        self,
        message: dict[str, Any],
        *,
        prompt_body: str | bytes | None = None,
        object_channel: Any = None,
    ) -> dict[str, Any]:
        """Run the local flattened or cross-host nested stage protocol."""
        if isinstance(message.get("command"), dict):
            from hephaestus.fleet.pipeline_stage_runner import run_stage as run_pipeline_stage

            return run_pipeline_stage(
                self, message, prompt_body=prompt_body, object_channel=object_channel
            )
        from hephaestus.fleet.stage_runner import run_stage as run_local_stage

        resolved = prompt_body.decode() if isinstance(prompt_body, bytes) else prompt_body
        return run_local_stage(self, message, prompt_body=resolved)

    def _execute(self, command: dict[str, Any]) -> dict[str, Any]:
        operation = command["operation"]
        if operation == "drain":
            self.journal.append("drain", {"draining": True})
            return result_for(command, "completed", draining=True)
        if operation == "start":
            return self._start_session(command)
        session = self.journal.sessions.get(command["targetId"])
        if session is None:
            raise ValueError("session_not_found")
        if session.get("released", False):
            raise ValueError("session_cancelled")
        if operation == "input":
            return self._input(command, session)
        if operation == "respond":
            return self._respond(command, session)
        if operation in {"interrupt", "cancel"}:
            return self._interrupt(command, session)
        if operation == "resume":
            return self._resume(command, session)
        raise ValueError("unsupported_operation")

    def _resume(self, command: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        self.execution_guard(session, True)
        if self.environment_registry is not None:
            self.environment_registry.parameters(session, "thread/resume")
        if session.get("backgroundCleanup") == "unconfirmed":
            raise ValueError("background_cleanup_requires_reconciliation")
        interrupted = session["activity"] == "idle" and session.get("outcome") == "interrupted"
        if not interrupted and session["activity"] not in {"disconnected", "unknown"}:
            raise ValueError("session_not_resumable")
        if not session.get("providerThreadId"):
            raise ValueError("thread_identity_unknown")
        if not _reserved(session):
            if self._reservation_count() >= self.capacity:
                raise ValueError("worker_capacity")
            session["admissionReserved"] = True
        session.pop("backgroundCleanup", None)
        session.pop("providerBackgroundCleanup", None)
        self.journal.append("session", session)
        result = self.provider.request(
            "thread/resume",
            {
                **self._thread_parameters(session),
                "threadId": session["providerThreadId"],
                "excludeTurns": True,
            },
        )
        if result["thread"]["id"] != session["providerThreadId"]:
            raise ProviderError("resume_identity_mismatch")
        session.pop("stopCommandId", None)
        session.pop("stopOperation", None)
        session["outcome"] = None
        self._activity(session, "idle")
        return result_for(command, "completed", sessionId=session["sessionId"])

    def _thread_parameters(self, session: dict[str, Any]) -> dict[str, Any]:
        if self.provider_container:
            # The provider and its tools share the agent container. There is no
            # host-side environment selection or host path visible to Codex.
            tool_environment = {
                "inherit": "none",
                "ignore_default_excludes": False,
                "experimental_use_profile": False,
                "set": container_environment(AGENT_ENVIRONMENT, self.toolchain),
            }
            return {
                "cwd": CONTAINER_WORKSPACE,
                "runtimeWorkspaceRoots": [CONTAINER_WORKSPACE],
                "permissions": "fleet",
                "approvalPolicy": "on-request",
                "approvalsReviewer": "user",
                "config": {
                    "permissions": {
                        "fleet": {
                            "filesystem": {":minimal": "read", CONTAINER_WORKSPACE: "write"},
                            "network": {"enabled": True},
                        }
                    },
                    "agents": {"enabled": False},
                    "features": {
                        "multi_agent": False,
                        "multi_agent_v2": False,
                        "shell_snapshot": False,
                    },
                    "shell_environment_policy": tool_environment,
                },
            }
        workspace = session["workspace"]
        selection = self._environment_parameters(session, "thread/start")
        tool_environment = shell_environment_policy(Path(workspace))
        filesystem = {
            ":minimal": "read",
            workspace: "write",
            str(self.codex_home): "deny",
            str(self.journal.directory.resolve()): "deny",
        }
        if selection:
            workspace = selection["environments"][0]["cwd"]
            filesystem = {":minimal": "read", workspace: "write"}
            tool_environment = {
                **tool_environment,
                "set": container_environment(TOOL_ENVIRONMENT, self.toolchain),
            }
        profile = {
            "filesystem": filesystem,
            "network": {"enabled": self.containment_supervisor is not None},
        }
        return {
            **selection,
            "cwd": workspace,
            "runtimeWorkspaceRoots": [workspace],
            "permissions": "fleet",
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "config": {
                "permissions": {"fleet": profile},
                "agents": {"enabled": False},
                "features": {
                    "multi_agent": False,
                    "multi_agent_v2": False,
                    "shell_snapshot": False,
                },
                "shell_environment_policy": tool_environment,
            },
        }

    def _environment_parameters(self, session: dict[str, Any], operation: str) -> dict[str, Any]:
        if self.provider_container or self.environment_registry is None:
            return {}
        return self.environment_registry.parameters(session, operation)

    def _require_execution(self, session: dict[str, Any], active: bool) -> None:
        """Require the selected assignment's current supervisor-owned boundary."""
        try:
            if sys.platform != "linux" or self.environment_registry is None:
                require_execution_platform(sys.platform)
            if self.capacity != 1:
                raise ValueError("contained_execution_requires_capacity_one")
            registry = self.environment_registry
            owner = self.containment_supervisor
            if registry is None or owner is None:
                raise ValueError("containment_supervisor_required")
            lease = registry.lease_for(session)
            if lease.lease_id is None:
                raise ValueError("containment_supervisor_required")
            with owner.operation_lock:
                if binding_digest(owner.inspect(lease.lease_id)) != lease.binding_digest:
                    raise ValueError("environment_binding_mismatch")
                # A containerized provider owns the app-server itself, so the
                # container is active before the first session is created.
                owner.observe_execution(
                    lease.lease_id, active=True if self.provider_container else active
                )
        except (KeyError, TypeError, OSError, RuntimeError) as error:
            if session.get("sessionId") in self.journal.sessions:
                self._activity(session, "unknown", "container_observation_unavailable")
            raise ValueError("container_observation_unavailable") from error
        except ValueError as error:
            if session.get("sessionId") in self.journal.sessions:
                self._activity(session, "unknown", str(error))
            raise

    def _start_session(self, command: dict[str, Any]) -> dict[str, Any]:
        if self.journal.draining:
            raise ValueError("worker_draining")
        if command["targetId"] in self.journal.sessions:
            raise ValueError("session_exists")
        if self._reservation_count() >= self.capacity:
            raise ValueError("worker_capacity")
        payload = _assignment_payload(command)
        try:
            workspace = (self.workspace_root / _text(payload.get("workspace"))).resolve(strict=True)
        except OSError as error:
            raise ValueError("workspace_not_found") from error
        if workspace == self.workspace_root or not workspace.is_relative_to(self.workspace_root):
            raise ValueError("workspace_outside_root")
        if not workspace.is_dir():
            raise ValueError("workspace_not_directory")
        for existing in self.journal.sessions.values():
            if existing.get("released", False):
                continue
            other = Path(existing["workspace"])
            if workspace.is_relative_to(other) or other.is_relative_to(workspace):
                raise ValueError("workspace_owned")
        issue_refs = payload.get("issueRefs", [])
        if not isinstance(issue_refs, list) or len(issue_refs) > 100:
            raise ValueError("invalid_issue_refs")
        session = {
            **self.identity,
            "sessionId": command["targetId"],
            "workspace": str(workspace),
            **{
                key: _text(payload.get(key))
                for key in ("agentId", "taskId", "executionId", "stage")
            },
            "issueRefs": [_text(value) for value in issue_refs],
            "providerThreadId": None,
            "providerTurnId": None,
            "activity": "unknown",
            "waitingReason": None,
            "released": False,
            "admissionReserved": True,
            "outcome": None,
        }
        self.execution_guard(session, False)
        # A workspace reservation must survive a lost thread/start response.
        self.journal.append("session", session)
        result = self.provider.request(
            "thread/start", {**self._thread_parameters(session), "ephemeral": False}
        )
        session["providerThreadId"] = _text(result["thread"]["id"])
        self.journal.append("session", session)
        self.execution_guard(session, True)
        self._activity(session, "idle")
        return result_for(
            command,
            "completed",
            sessionId=session["sessionId"],
            providerThreadId=session["providerThreadId"],
        )

    def _input(self, command: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        if self.journal.draining:
            raise ValueError("worker_draining")
        if not _reserved(session):
            raise ValueError("session_not_admitted")
        if session["activity"] in {"disconnected", "unknown", "waiting_approval", "waiting_input"}:
            raise ValueError("session_not_ready")
        text = command["payload"].get("text")
        if not isinstance(text, str) or not text or len(text) > 512 * 1024:
            raise ValueError("invalid_input")
        params = {
            "threadId": session["providerThreadId"],
            "input": [{"type": "text", "text": text}],
        }
        self.execution_guard(session, True)
        selection = self._environment_parameters(session, "turn/start")
        job = self.jobs.for_session(session["sessionId"])
        if job is not None and job["lease"] != self._job_lease(session):
            raise ValueError("job_lease_mismatch")
        self.jobs.before_input(command, session)
        method = "turn/start"
        if session["activity"] != "idle":
            method = "turn/steer"
            params["expectedTurnId"] = session["providerTurnId"]
        else:
            params.update(selection)
        # Persist invalidation before a provider call can admit another turn.
        session.pop("backgroundCleanup", None)
        session.pop("providerBackgroundCleanup", None)
        self.journal.append("session", session)
        result = self.provider.request(method, params)
        if method == "turn/start":
            session.pop("stopCommandId", None)
            session.pop("stopOperation", None)
            session["outcome"] = None
            session["providerTurnId"] = _text(result["turn"]["id"])
            self.jobs.started(session)
        self._activity(session, "model_working")
        return result_for(command, "completed", providerTurnId=session["providerTurnId"])

    def _respond(self, command: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        request_id = command["payload"].get("requestId")
        if not isinstance(request_id, (str, int)):
            raise ValueError("invalid_request_id")
        pending = self.pending.get(request_id)
        if pending is None or pending["sessionId"] != session["sessionId"]:
            raise ValueError("request_not_owned")
        if session["activity"] not in {"waiting_approval", "waiting_input"} or session.get(
            "stopCommandId"
        ):
            raise ValueError("request_not_active")
        if not _current_turn(session, pending["params"].get("turnId")):
            raise ValueError("request_not_active")
        response = command["payload"].get("response")
        if not isinstance(response, dict):
            raise ValueError("invalid_response")
        if pending["method"] != "item/tool/requestUserInput":
            if response.get("decision") not in {"accept", "decline", "cancel"}:
                raise ValueError("unsupported_approval_decision")
        elif not isinstance(response.get("answers"), dict):
            raise ValueError("invalid_answers")
        self.execution_guard(session, True)
        self.provider.respond(request_id, response)
        self._drop_pending(request_id)
        self._activity(session, "model_working")
        return result_for(command, "completed", requestId=request_id)

    def _interrupt(self, command: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        if command["operation"] == "cancel" and session["activity"] == "idle":
            return self._cancel_idle(command, session)
        if not session.get("providerTurnId") or session["activity"] == "idle":
            raise ValueError("no_active_turn")
        self.provider.request(
            "turn/interrupt",
            {
                "threadId": session["providerThreadId"],
                "turnId": session["providerTurnId"],
            },
        )
        session["stopCommandId"] = command["commandId"]
        session["stopOperation"] = command["operation"]
        self.journal.append("session", session)
        return result_for(command, "accepted", waitingReason="provider_stop_confirmation")

    def _cancel_idle(self, command: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        result = self.provider.request(
            "thread/read",
            {
                "threadId": session["providerThreadId"],
                "includeTurns": False,
            },
        )
        thread = result.get("thread", {})
        if (
            thread.get("id") != session["providerThreadId"]
            or thread.get("status", {}).get("type") != "idle"
        ):
            self._activity(session, "unknown", "provider_not_confirmed_idle")
            raise ValueError("provider_not_confirmed_idle")
        session["stopCommandId"] = command["commandId"]
        session["stopOperation"] = "cancel"
        self.journal.append("session", session)
        if not self._clean_background_terminals(session):
            raise ValueError("background_cleanup_unconfirmed")
        if not self._confirm_contained_disposal(session):
            raise ValueError("container_disposal_unconfirmed")
        job = self.jobs.for_session(session["sessionId"])
        if job is not None and job["result"] is None:
            self.jobs.unknown(job, "job_cancelled")
        session["released"] = True
        session["admissionReserved"] = False
        session["outcome"] = "cancelled"
        self._activity(session, "idle", commandId=command["commandId"])
        return result_for(command, "completed", sessionId=session["sessionId"])

    def _confirm_contained_disposal(self, session: dict[str, Any]) -> bool:
        """Retain ownership until the selected supervisor records matching disposal."""
        if self.environment_registry is None:
            return True
        try:
            lease = self.environment_registry.lease_for(session)
            owner = self.containment_supervisor
            if owner is None or lease.lease_id is None:
                raise ValueError("containment_supervisor_required")
            with owner.operation_lock:
                retained = owner.inspect(lease.lease_id)
                if binding_digest(retained) != lease.binding_digest:
                    raise ValueError("environment_binding_mismatch")
                if retained["phase"] in {"created", "active"}:
                    result = owner.dispose(lease.lease_id)
                else:
                    # An uncertain remove is observed, never submitted again.
                    result = owner.reconcile(lease.lease_id)
                disposal = dict(result.get("disposal", {}))
                digest = disposal.pop("digest", None)
                expected_digest = hashlib.sha256(
                    json.dumps(disposal, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                if (
                    result["phase"] != "disposed"
                    or binding_digest(result) != lease.binding_digest
                    or disposal.get("confirmed") is not True
                    or disposal.get("leaseId") != lease.lease_id
                    or disposal.get("containerId") != lease.container_id
                    or disposal.get("spec") != result["spec"]
                    or not disposal.get("before")
                    or disposal["before"] != result.get("disposalBefore")
                    or not disposal.get("observedAt")
                    or digest != expected_digest
                ):
                    raise ValueError("container_disposal_unconfirmed")
        except (KeyError, TypeError, OSError, ValueError, RuntimeError):
            session["backgroundCleanup"] = "unconfirmed"
            session["outcome"] = None
            self._activity(session, "unknown", "container_disposal_unconfirmed")
            return False
        session["containmentDisposal"] = {"leaseId": lease.lease_id, "digest": digest}
        session["backgroundCleanup"] = "confirmed_empty"
        self.journal.append("session", session)
        return True

    def _record_provider_cleanup(self, session: dict[str, Any], confirmed: bool) -> None:
        """Separate provider terminal absence from complete contained cleanup."""
        status = "confirmed_empty" if confirmed else "unconfirmed"
        if self.environment_registry is None:
            session["backgroundCleanup"] = status
        else:
            session["providerBackgroundCleanup"] = status
            session["backgroundCleanup"] = "unconfirmed"

    def _clean_background_terminals(self, session: dict[str, Any]) -> bool:
        params = {"threadId": session["providerThreadId"]}
        deadline = time.monotonic() + 1.0
        try:
            self.provider.request("thread/backgroundTerminals/clean", params, timeout=1.0)
            # A clean response confirms submission only. Observe the real inventory.
            for _ in range(3):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                inventory = self.provider.request(
                    "thread/backgroundTerminals/list", params, timeout=remaining
                )
                if inventory.get("data") == [] and not inventory.get("nextCursor"):
                    self._record_provider_cleanup(session, True)
                    return True
                time.sleep(0.02)
        except ProviderError:
            pass
        self._record_provider_cleanup(session, False)
        session["outcome"] = None
        self._activity(session, "unknown", "background_cleanup_unconfirmed")
        return False

    def _observe_background_inventory(self, session: dict[str, Any]) -> str | None:
        self._record_provider_cleanup(session, False)
        try:
            inventory = self.provider.request(
                "thread/backgroundTerminals/list",
                {"threadId": session["providerThreadId"]},
                timeout=1.0,
            )
            if inventory.get("data") == [] and not inventory.get("nextCursor"):
                self._record_provider_cleanup(session, True)
                return (
                    "container_cleanup_unconfirmed"
                    if self.environment_registry is not None
                    else None
                )
        except ProviderError:
            pass
        return "background_cleanup_unconfirmed"

    def _activity(
        self, session: dict[str, Any], activity: str, reason: str | None = None, **details: Any
    ) -> None:
        session = {
            **session,
            "activity": activity,
            "waitingReason": reason,
            "observedAt": datetime.now(UTC).isoformat(),
        }
        self.journal.append("session", session)
        self._activity_emitted[session["sessionId"]] = self.activity_clock()
        fact = {
            key: value
            for key, value in session.items()
            if key
            not in {
                "workspace",
                "stopOperation",
                "providerBackgroundCleanup",
                "providerOutcome",
                "containmentDisposal",
                "outputCaptureUnavailable",
            }
        }
        fact.update(details)
        sequence = len(self.journal.events) + 1
        self.journal.append(
            "event",
            {
                "schema": "hi/fleet/v1",
                "seq": sequence,
                "sourceSequence": sequence,
                "workerId": self.identity["workerId"],
                "generation": self.generation,
                "eventId": f"{self.identity['workerId']}:{self.generation}:{sequence}",
                "kind": "activity",
                "targetKind": "sessions",
                "targetId": session["sessionId"],
                "event": fact,
            },
        )

    def poll(self) -> None:
        """Route available protocol observations to their bound logical agent."""
        for message in self.provider.drain_notifications():
            self._notification(message)
        if self.provider.failed:
            for session in list(self.journal.sessions.values()):
                job = self.jobs.for_session(session["sessionId"])
                if job is not None and job["phase"] in {"associated", "dispatching", "running"}:
                    self.jobs.unknown(job, "provider_disconnected")
                if session["activity"] != "unknown" and not session.get("released", False):
                    self._activity(session, "unknown", "provider_disconnected")

    def _notification(self, message: dict[str, Any]) -> None:
        method = message["method"]
        params = message.get("params", {})
        thread_id = params.get("threadId") or params.get("thread", {}).get("id")
        session = next(
            (
                item
                for item in self.journal.sessions.values()
                if item["providerThreadId"] == thread_id
            ),
            None,
        )
        if session is None:
            if "id" in message:
                self.provider.reject(message["id"])
            return
        if session.get("released", False):
            if "id" in message:
                self.provider.reject(message["id"])
            return
        if "id" in message:
            self._server_request(message, session)
            return
        if method == "turn/started":
            if _current_turn(session, params.get("turn", {}).get("id")):
                self._activity(session, "model_working")
        elif method == "turn/completed":
            self._turn_completed(session, params)
        elif method in {"item/started", "item/completed"}:
            self._item_activity(session, method, params)
        elif method == "error":
            self._activity(session, "unknown", "provider_error")
        elif method in LIVE_ACTIVITY_METHODS:
            self._refresh_activity(session, params)

    def _item_activity(self, session: dict[str, Any], method: str, params: dict[str, Any]) -> None:
        conflict = self.jobs.capture(session, params) if method == "item/completed" else None
        if conflict is not None:
            session["outcome"] = None
            self._activity(session, "unknown", conflict)
            return
        if not _current_turn(session, params.get("turnId")):
            return
        item = params.get("item", {})
        if method == "item/completed" and not session.get("outputCaptureUnavailable", False):
            try:
                if any(session.get(key) != value for key, value in self.identity.items()):
                    raise ValueError("output_owner_mismatch")
                retain_command(self.journal.directory, session, params)
            except (OSError, ValueError):
                # A retained failure flag prevents export of stale capture counts.
                session["outputCaptureUnavailable"] = True
        activity = (
            "tool_running"
            if item.get("type") in _TOOLS and method == "item/started"
            else "model_working"
        )
        self._activity(session, activity, itemType=item.get("type"))

    def _refresh_activity(self, session: dict[str, Any], params: dict[str, Any]) -> None:
        if session["activity"] not in {"model_working", "tool_running"}:
            return
        if params.get("turnId") != session.get("providerTurnId"):
            return
        since = self.activity_clock() - self._activity_emitted.get(session["sessionId"], 0.0)
        if since >= _ACTIVITY_REFRESH_SECONDS:
            self._activity(session, session["activity"], session["waitingReason"])

    def _server_request(self, message: dict[str, Any], session: dict[str, Any]) -> None:
        method = message["method"]
        request_id = message["id"]
        params = message["params"]
        if (
            method not in _REQUESTS
            or not _current_turn(session, params.get("turnId"))
            or session.get("stopCommandId")
        ):
            self.provider.reject(request_id)
            return
        retained = {
            "id": request_id,
            "method": method,
            "params": params,
            "sessionId": session["sessionId"],
        }
        try:
            request_bytes = len(
                json.dumps(
                    retained,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    allow_nan=False,
                ).encode("utf-8")
            )
        except (TypeError, ValueError):
            self.provider.reject(request_id)
            self._activity(session, "unknown", "provider_request_invalid")
            return
        if (
            request_id in self.pending
            or len(self.pending) >= _PENDING_REQUEST_MAX_RECORDS
            or self._pending_bytes + request_bytes > _PENDING_REQUEST_MAX_BYTES
        ):
            self.provider.reject(request_id)
            self._activity(session, "unknown", "provider_request_limit")
            return
        self.pending[request_id] = retained
        self._pending_sizes[request_id] = request_bytes
        self._pending_bytes += request_bytes
        self._activity(session, _REQUESTS[method], method, requestId=request_id)

    def _drop_pending(self, request_id: str | int) -> None:
        """Remove one pending request and release its memory-budget receipt."""
        del self.pending[request_id]
        self._pending_bytes -= self._pending_sizes.pop(request_id)

    def _turn_completed(self, session: dict[str, Any], params: dict[str, Any]) -> None:
        turn = params["turn"]
        if turn.get("id") != session.get("providerTurnId"):
            return
        for request_id, pending in list(self.pending.items()):
            if pending["sessionId"] == session["sessionId"]:
                self._drop_pending(request_id)
        if self._complete_job(session, turn):
            return
        status = turn.get("status")
        outcome = status if status in {"completed", "failed", "interrupted"} else "unknown"
        if (
            status == "interrupted"
            and session.get("stopCommandId")
            and not self._clean_background_terminals(session)
        ):
            return
        if status == "interrupted" and session.get("stopOperation") == "cancel":
            if not self._confirm_contained_disposal(session):
                return
            outcome = "cancelled"
            session["released"] = True
        elif (
            status == "interrupted"
            and session.get("stopCommandId")
            and self.environment_registry is not None
        ):
            session["providerOutcome"] = "interrupted"
            session["outcome"] = None
            self._activity(session, "unknown", "contained_interrupt_requires_reconciliation")
            return
        if status == "interrupted" and session.get("stopCommandId"):
            session["admissionReserved"] = False
        session["outcome"] = outcome
        reason = None
        if status in {"completed", "failed"}:
            reason = self._observe_background_inventory(session)
        self._activity(
            session,
            "idle" if outcome != "unknown" else "unknown",
            reason,
            outcome=outcome,
            commandId=session.get("stopCommandId"),
        )

    def inventory(self) -> dict[str, Any]:
        """Report retained identities and current observed execution activity."""
        self.poll()
        return {
            **self.identity,
            "capacity": self.capacity,
            "draining": self.journal.draining,
            "activeReservations": self._reservation_count(),
            "sessions": list(self.journal.sessions.values()),
        }

    def _reservation_count(self) -> int:
        return sum(_reserved(item) for item in self.journal.sessions.values())

    def events(self, after: int, *, limit: int = 500) -> dict[str, Any]:
        """Return metadata events with a cursor in this worker's ordered journal."""
        self.poll()
        if type(after) is not int or after < 0 or after > len(self.journal.events):
            raise ValueError("invalid_event_cursor")
        if not 1 <= limit <= 500:
            raise ValueError("invalid_event_limit")
        events = self.journal.events[after : after + limit]
        return {"events": events, "cursor": events[-1]["seq"] if events else after}

    def close(self) -> None:
        """Stop the owned provider before releasing its journal writer."""
        if self._closed:
            return
        confirmed = False
        try:
            try:
                confirmed = self.provider.close()
            finally:
                if self._provider_attempted:
                    self.journal.append("runtime", {"pid": None, "uncertain": not confirmed})
        finally:
            self.journal.close()
            self._closed = True
