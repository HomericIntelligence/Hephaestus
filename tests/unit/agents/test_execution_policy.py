"""Behavioral contracts for Pi's immutable execution-policy matrix."""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from hephaestus.agents import runtime as agent_runtime
from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionPolicy,
    ExecutionPolicyError,
    ExecutionRequest,
    FilesystemMode,
    NetworkMode,
    SessionLifecycle,
    intersect_child_policy,
    resolve_policy,
)
from hephaestus.agents.model_selection import AgentModelSelection
from hephaestus.agents.pi_session import (
    PiSessionBindingError,
    create_pi_binding,
    validate_pi_binding,
)


def test_pi_isolation_adapter_has_a_checked_process_start_boundary() -> None:
    """The public adapter contract receives the operation deadline callback."""
    parameters = inspect.signature(agent_runtime.PiIsolationAdapter.invoke).parameters

    assert tuple(parameters) == (
        "self",
        "policy",
        "command",
        "environment",
        "prompt",
        "cwd",
        "timeout",
        "model",
        "session_id",
        "process_tracker",
        "remaining_timeout",
    )


def test_pi_isolation_adapter_rejects_the_previous_invoke_contract() -> None:
    """An adapter without the checked process-start callback is invalid."""

    class PreviousAdapter:
        def invoke(
            self,
            *,
            policy: ExecutionPolicy,
            command: list[str],
            environment: dict[str, str],
            prompt: str,
            cwd: Path,
            timeout: int,
            model: str,
            session_id: str | None,
            process_tracker: agent_runtime.ProcessTracker | None,
        ) -> agent_runtime.AgentRunResult:
            raise AssertionError("an invalid adapter must not run")

    supported = agent_runtime._supports_pi_isolation_adapter_invoke_contract(PreviousAdapter())
    assert supported is False


def test_pr_review_one_shot_uses_the_read_only_review_policy() -> None:
    """Direct review resolves the same least-privilege matrix entry as queue review."""
    policy = resolve_policy(
        ExecutionRequest(
            AgentRole.PR_REVIEWER,
            AgentOperation.PR_REVIEW,
            SessionLifecycle.ONE_SHOT,
        )
    )

    assert policy.filesystem is FilesystemMode.CHECKOUT_RO
    assert policy.builtins == frozenset({"read", "grep", "find", "ls", "bash"})
    assert policy.skills == frozenset({"athena:pr-review"})
    assert policy.subagent is False
    assert policy.network is NetworkMode.CONSTRAINED_WEB_RELAY


def test_rebase_conflict_policy_is_edit_only() -> None:
    """Conflict turns can edit the worktree but cannot use a shell or delegation."""
    operation = getattr(AgentOperation, "REBASE_CONFLICT", None)
    assert operation is not None
    for lifecycle in (SessionLifecycle.START_NEW, SessionLifecycle.RESUME_REQUIRED):
        policy = resolve_policy(
            ExecutionRequest(
                AgentRole.IMPLEMENTER,
                operation,
                lifecycle,
            )
        )

        assert policy.filesystem is FilesystemMode.WORKTREE_RW
        assert policy.builtins == frozenset({"read", "grep", "find", "ls", "write", "edit"})
        assert policy.skills == frozenset()
        assert policy.subagent is False
        assert policy.network is NetworkMode.PROVIDER_RELAY


def test_unknown_lifecycle_fails_closed() -> None:
    """A permitted role/operation cannot be started with an invented lifecycle."""
    with pytest.raises(ExecutionPolicyError, match="not permitted"):
        resolve_policy(
            ExecutionRequest(
                AgentRole.PLANNER,
                AgentOperation.PLAN,
                SessionLifecycle.RESUME_REQUIRED,
            )
        )


def test_delegation_is_na_until_a_child_policy_broker_is_available() -> None:
    """Pi never exposes a child launch that bypasses policy intersection."""
    parent = resolve_policy(
        ExecutionRequest(
            AgentRole.IMPLEMENTER,
            AgentOperation.ADDRESS_REVIEW,
            SessionLifecycle.START_NEW,
        )
    )
    requested = resolve_policy(
        ExecutionRequest(
            AgentRole.PR_REVIEWER,
            AgentOperation.PR_REVIEW,
            SessionLifecycle.START_NEW,
        )
    )

    assert parent.subagent is False
    with pytest.raises(ExecutionPolicyError, match="does not permit subagent"):
        intersect_child_policy(parent, requested)


def test_child_policy_intersection_can_only_reduce_parent_capabilities() -> None:
    """A brokered child keeps only capabilities granted by both policies."""
    parent = ExecutionPolicy(
        role=AgentRole.IMPLEMENTER,
        operation=AgentOperation.ADDRESS_REVIEW,
        permitted_lifecycles=frozenset({SessionLifecycle.START_NEW}),
        filesystem=FilesystemMode.WORKTREE_RW,
        builtins=frozenset({"read", "write"}),
        skills=frozenset({"athena:pr-review", "shared"}),
        subagent=True,
        network=NetworkMode.CONSTRAINED_WEB_RELAY,
    )
    requested = ExecutionPolicy(
        role=AgentRole.PR_REVIEWER,
        operation=AgentOperation.PR_REVIEW,
        permitted_lifecycles=frozenset({SessionLifecycle.ONE_SHOT}),
        filesystem=FilesystemMode.CHECKOUT_RO,
        builtins=frozenset({"read", "bash"}),
        skills=frozenset({"athena:pr-review", "ungranted"}),
        subagent=True,
        network=NetworkMode.CONSTRAINED_WEB_RELAY,
    )

    child = intersect_child_policy(parent, requested)

    assert child.filesystem is FilesystemMode.CHECKOUT_RO
    assert child.builtins == frozenset({"read"})
    assert child.skills == frozenset({"athena:pr-review"})
    assert child.subagent is False
    assert child.network is NetworkMode.CONSTRAINED_WEB_RELAY


def test_child_policy_intersection_rejects_filesystem_widening() -> None:
    """A child cannot exchange a writable worktree for another writable root."""
    parent = ExecutionPolicy(
        role=AgentRole.IMPLEMENTER,
        operation=AgentOperation.IMPLEMENT,
        permitted_lifecycles=frozenset({SessionLifecycle.START_NEW}),
        filesystem=FilesystemMode.WORKTREE_RW,
        builtins=frozenset({"read", "write"}),
        skills=frozenset(),
        subagent=True,
        network=NetworkMode.PROVIDER_RELAY,
    )
    requested = ExecutionPolicy(
        role=AgentRole.LEARNER,
        operation=AgentOperation.LEARN,
        permitted_lifecycles=frozenset({SessionLifecycle.START_NEW}),
        filesystem=FilesystemMode.MNEMOSYNE_RW,
        builtins=frozenset({"read", "write"}),
        skills=frozenset(),
        subagent=False,
        network=NetworkMode.PROVIDER_RELAY,
    )

    with pytest.raises(ExecutionPolicyError, match="would widen parent"):
        intersect_child_policy(parent, requested)


def test_pi_policy_args_never_advertise_an_unbrokered_subagent_tool() -> None:
    """Provider-visible flags cannot create a child execution path."""
    policy = resolve_policy(
        ExecutionRequest(
            AgentRole.PR_REVIEWER,
            AgentOperation.PR_REVIEW,
            SessionLifecycle.ONE_SHOT,
        )
    )

    assert "subagent" not in policy.builtins


def test_ready_pi_is_explicitly_na_without_a_registered_isolation_adapter(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stock installations reject Pi before a queue or wrapper can start it."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(
        agent_runtime,
        "is_agent_authenticated",
        lambda _agent, **_kwargs: True,
    )
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setattr(agent_runtime, "entry_points", pytest.fail, raising=False)

    with pytest.raises(agent_runtime.PiIsolationUnavailableError, match="Pi automation is N/A"):
        agent_runtime.resolve_agent("pi", cwd=tmp_path)


def test_registered_host_adapter_admits_pi_selection(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host integration has one explicit registration path before Pi is selected."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    class Adapter:
        def invoke(self, **_kwargs: object) -> agent_runtime.AgentRunResult:
            raise AssertionError("selection must not invoke the adapter")

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(
        agent_runtime,
        "is_agent_authenticated",
        lambda _agent, **_kwargs: True,
    )
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "must-not-be-loaded")
    monkeypatch.setattr(agent_runtime, "entry_points", pytest.fail, raising=False)

    agent_runtime.register_pi_isolation_adapter(Adapter())

    assert agent_runtime.resolve_agent("pi", cwd=tmp_path) == "pi"


def test_named_host_adapter_entry_point_admits_fresh_cli_process(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicitly selected installed adapter bootstraps a fresh process."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    class Adapter:
        def invoke(self, **_kwargs: object) -> agent_runtime.AgentRunResult:
            raise AssertionError("selection must not invoke the adapter")

    class EntryPoint:
        def load(self) -> object:
            def factory() -> Adapter:
                return Adapter()

            return factory

    observed: list[dict[str, str]] = []

    def entry_points(**kwargs: str) -> tuple[EntryPoint, ...]:
        observed.append(kwargs)
        return (EntryPoint(),)

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(agent_runtime, "is_agent_authenticated", lambda _agent, **_kwargs: True)
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setattr(agent_runtime, "entry_points", entry_points, raising=False)
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "poison-broker")

    assert (
        agent_runtime.resolve_agent("pi", cwd=tmp_path, pi_isolation_adapter="operator-broker")
        == "pi"
    )
    assert observed == [
        {
            "group": "hephaestus.pi_isolation_adapters",
            "name": "operator-broker",
        }
    ]
    assert agent_runtime._PI_ISOLATION_ADAPTER is not None


def test_installed_host_adapter_bootstraps_in_a_fresh_python_process(tmp_path) -> None:
    """Installed entry-point metadata is sufficient without in-process registration."""
    fixture_root = tmp_path / "fixture"
    fixture_root.mkdir()
    (fixture_root / "fixture_adapter.py").write_text(
        "class Adapter:\n"
        "    def invoke(self, **kwargs):\n"
        "        raise AssertionError('selection must not invoke the adapter')\n"
        "\n"
        "def create_adapter():\n"
        "    return Adapter()\n",
        encoding="utf-8",
    )
    metadata = fixture_root / "fixture_adapter-1.0.dist-info"
    metadata.mkdir()
    (metadata / "entry_points.txt").write_text(
        "[hephaestus.pi_isolation_adapters]\nprocess-fixture = fixture_adapter:create_adapter\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(fixture_root), env.get("PYTHONPATH", "")) if part
    )
    process_code = (
        "from hephaestus.agents import runtime; "
        + "runtime._require_pi_isolation_adapter('process-fixture'); print('loaded')"
    )

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            process_code,
        ],
        check=False,
        capture_output=True,
        env=env,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "loaded"


def test_named_host_adapter_bootstraps_before_direct_policy_dispatch(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct library callers load the selected adapter before provider dispatch."""
    received: dict[str, object] = {}

    class Adapter:
        def invoke(self, **_kwargs: object) -> agent_runtime.AgentRunResult:
            raise AssertionError("dispatch is exercised through the proven runtime seam")

    class EntryPoint:
        def load(self) -> object:
            return Adapter

    monkeypatch.setattr(
        agent_runtime, "_require_pi_automation_admission", lambda _cwd, **_kwargs: None
    )
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setattr(
        agent_runtime, "entry_points", lambda **_kwargs: (EntryPoint(),), raising=False
    )
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "poison-broker")
    monkeypatch.setattr(
        agent_runtime,
        "_run_pi_with_policy",
        lambda **kwargs: received.update(kwargs) or agent_runtime.AgentRunResult("reviewed", ""),
    )
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.PR_REVIEW,
        SessionLifecycle.ONE_SHOT,
    )

    agent_runtime.load_pi_isolation_adapter("operator-broker")
    result = agent_runtime.run_agent_text(
        "pi",
        "review",
        cwd=tmp_path,
        timeout=30,
        model="private-model",
        execution_request=request,
    )

    assert result.stdout == "reviewed"
    assert received["prompt"] == "review"


@pytest.mark.parametrize("match_count", [0, 2])
def test_named_host_adapter_requires_one_exact_entry_point(
    tmp_path, monkeypatch: pytest.MonkeyPatch, match_count: int
) -> None:
    """A missing or ambiguous broker selection fails before authentication."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    class EntryPoint:
        pass

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(agent_runtime, "is_agent_authenticated", pytest.fail)
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setattr(
        agent_runtime,
        "entry_points",
        lambda **_kwargs: tuple(EntryPoint() for _index in range(match_count)),
        raising=False,
    )
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "poison-broker")

    with pytest.raises(
        agent_runtime.PiIsolationUnavailableError,
        match="not installed exactly once",
    ):
        agent_runtime.resolve_agent("pi", cwd=tmp_path, pi_isolation_adapter="operator-broker")


@pytest.mark.parametrize("failure", ["discover", "load", "initialize"])
def test_named_host_adapter_sanitizes_external_factory_failures(
    tmp_path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Private diagnostics never escape discovery, loading, or initialization."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    class EntryPoint:
        def load(self) -> object:
            if failure == "load":
                raise RuntimeError("private load diagnostic")

            def factory() -> object:
                raise RuntimeError("private initialization diagnostic")

            return factory

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(agent_runtime, "is_agent_authenticated", pytest.fail)
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)

    def entry_points(**_kwargs: str) -> tuple[EntryPoint, ...]:
        if failure == "discover":
            raise RuntimeError("private discovery diagnostic")
        return (EntryPoint(),)

    monkeypatch.setattr(agent_runtime, "entry_points", entry_points, raising=False)
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "poison-broker")

    with pytest.raises(
        agent_runtime.PiIsolationUnavailableError,
        match="could not be discovered" if failure == "discover" else "could not be initialized",
    ) as exc_info:
        agent_runtime.resolve_agent("pi", cwd=tmp_path, pi_isolation_adapter="operator-broker")

    assert "private" not in str(exc_info.value)


def test_named_host_adapter_rejects_an_invalid_protocol(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A factory result without a callable invoke boundary remains unadmitted."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    class EntryPoint:
        def load(self) -> object:
            return object

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(agent_runtime, "is_agent_authenticated", pytest.fail)
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setattr(
        agent_runtime, "entry_points", lambda **_kwargs: (EntryPoint(),), raising=False
    )
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "poison-broker")

    with pytest.raises(
        agent_runtime.PiIsolationUnavailableError,
        match=r"does not implement invoke\(\)",
    ):
        agent_runtime.resolve_agent("pi", cwd=tmp_path, pi_isolation_adapter="operator-broker")


def test_named_host_adapter_sanitizes_protocol_attribute_failures(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """External attribute diagnostics never escape protocol validation."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    class Adapter:
        @property
        def invoke(self) -> object:
            raise RuntimeError("private validation diagnostic")

    class EntryPoint:
        def load(self) -> object:
            return Adapter

    monkeypatch.setattr(
        agent_runtime,
        "preflight_pi_environment",
        lambda _cwd, **_kwargs: PiPreflightResult.ready_result(),
    )
    monkeypatch.setattr(agent_runtime, "is_agent_authenticated", pytest.fail)
    monkeypatch.setattr(agent_runtime, "_PI_ISOLATION_ADAPTER", None)
    monkeypatch.setattr(
        agent_runtime, "entry_points", lambda **_kwargs: (EntryPoint(),), raising=False
    )
    monkeypatch.setenv("HEPH_PI_ISOLATION_ADAPTER", "poison-broker")

    with pytest.raises(
        agent_runtime.PiIsolationUnavailableError,
        match="does not implement invoke",
    ) as exc_info:
        agent_runtime.resolve_agent("pi", cwd=tmp_path, pi_isolation_adapter="operator-broker")

    assert "private" not in str(exc_info.value)


def test_pi_policy_dispatch_fails_before_provider_without_os_adapter(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi cannot treat model-visible tool flags as filesystem or network isolation."""
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
    )

    with pytest.raises(
        agent_runtime.PiIsolationUnavailableError,
        match=r"checkout_ro.*constrained_web",
    ):
        agent_runtime.run_agent_text(
            "pi",
            "review",
            cwd=tmp_path,
            timeout=30,
            model="private-model",
            execution_request=request,
        )


def test_pi_policy_dispatch_hands_read_only_and_network_policy_to_adapter(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only Pi dispatch seam gives the external adapter the full policy."""
    received: dict[str, object] = {}

    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_run_pi_with_policy",
        lambda **kwargs: received.update(kwargs) or agent_runtime.AgentRunResult("review", ""),
    )
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
    )

    result = agent_runtime.run_agent_text(
        "pi",
        "review",
        cwd=tmp_path,
        timeout=30,
        model="private-model",
        execution_request=request,
    )

    assert result.stdout == "review"
    policy = cast(ExecutionPolicy, received["policy"])
    assert policy.filesystem is FilesystemMode.CHECKOUT_RO
    assert policy.network is NetworkMode.CONSTRAINED_WEB_RELAY
    assert received.get("session_id") is None


def test_pi_session_start_rejects_a_binding_but_resume_requires_one(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New and one-shot calls reject a resume binding."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    binding = create_pi_binding(
        session_id="pi-session-123", cwd=tmp_path, role=AgentRole.PLANNER, model="model"
    )
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )
    start_request = ExecutionRequest(
        AgentRole.PLANNER, AgentOperation.PLAN, SessionLifecycle.START_NEW
    )

    with pytest.raises(PiSessionBindingError, match="start-new or one-shot"):
        agent_runtime.run_agent_session(
            "pi",
            "plan",
            cwd=tmp_path,
            timeout=30,
            model="model",
            pi_dir=pi_dir,
            execution_request=start_request,
            resume_binding=binding,
        )

    one_shot_request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.PR_REVIEW,
        SessionLifecycle.ONE_SHOT,
    )
    with pytest.raises(PiSessionBindingError, match="start-new or one-shot"):
        agent_runtime.run_agent_session(
            "pi",
            "review",
            cwd=tmp_path,
            timeout=30,
            model="model",
            pi_dir=pi_dir,
            execution_request=one_shot_request,
            resume_binding=binding,
        )

    received: dict[str, object] = {}

    monkeypatch.setattr(
        agent_runtime,
        "_run_pi_with_policy",
        lambda **kwargs: received.update(kwargs) or agent_runtime.AgentRunResult("amended", ""),
    )
    resume_request = ExecutionRequest(
        AgentRole.PLANNER, AgentOperation.AMEND, SessionLifecycle.RESUME_REQUIRED
    )
    result = agent_runtime.resume_agent_session(
        "pi",
        binding.session_id,
        "amend",
        cwd=tmp_path,
        timeout=30,
        model="model",
        pi_dir=pi_dir,
        execution_request=resume_request,
        resume_binding=binding,
    )

    assert received["session_id"] == binding.session_id
    assert result.session_id == binding.session_id


def test_pi_session_start_dispatches_without_resume_binding(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A START_NEW request reaches the adapter without an inherited session id."""
    received: dict[str, object] = {}

    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_run_pi_with_policy",
        lambda **kwargs: (
            received.update(kwargs)
            or agent_runtime.AgentRunResult("planned", "", session_id="pi-session-new")
        ),
    )
    request = ExecutionRequest(AgentRole.PLANNER, AgentOperation.PLAN, SessionLifecycle.START_NEW)

    result = agent_runtime.run_agent_session(
        "pi", "plan", cwd=tmp_path, timeout=30, model="model", execution_request=request
    )

    assert received["session_id"] is None
    assert result.session_id == "pi-session-new"
    assert result.session_binding is not None
    assert result.session_binding.session_id == "pi-session-new"


def test_pi_session_and_resume_keep_a_colon_in_the_base_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pi public session paths keep model and effort metadata separate."""
    received: list[dict[str, object]] = []
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )

    def run_pi(**kwargs: object) -> agent_runtime.AgentRunResult:
        received.append(kwargs)
        return agent_runtime.AgentRunResult("done", "", session_id="pi-session-colon")

    monkeypatch.setattr(agent_runtime, "_run_pi_with_policy", run_pi)
    start_request = ExecutionRequest(
        AgentRole.PLANNER,
        AgentOperation.PLAN,
        SessionLifecycle.START_NEW,
    )
    started = agent_runtime.run_agent_session(
        "pi",
        "plan",
        cwd=tmp_path,
        timeout=30,
        model="private/provider:model:future-effort",
        execution_request=start_request,
    )
    assert started.session_binding is not None

    resume_request = ExecutionRequest(
        AgentRole.PLANNER,
        AgentOperation.AMEND,
        SessionLifecycle.RESUME_REQUIRED,
    )
    agent_runtime.resume_agent_session(
        "pi",
        "pi-session-colon",
        "amend",
        cwd=tmp_path,
        timeout=30,
        model="private/provider:model:future-effort",
        execution_request=resume_request,
        resume_binding=started.session_binding,
    )

    model_selections = [cast(AgentModelSelection, call["model"]) for call in received]
    assert all(isinstance(selection, AgentModelSelection) for selection in model_selections)
    assert [selection.model for selection in model_selections] == [
        "private/provider:model",
        "private/provider:model",
    ]
    assert [call["thinking"] for call in received] == [
        "future-effort",
        "future-effort",
    ]


def test_pi_session_start_binds_the_operator_default_and_thinking_level(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi resolves and fingerprints its global default before dispatch."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text(
        '{"defaultProvider":"IFM","defaultModel":"K2-Horizon-0.9B","defaultThinkingLevel":"high"}',
        encoding="utf-8",
    )
    (pi_dir / "settings.json").chmod(0o600)
    received: dict[str, object] = {}
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_run_pi_with_policy",
        lambda **kwargs: (
            received.update(kwargs)
            or agent_runtime.AgentRunResult("planned", "", session_id="pi-session-default")
        ),
    )
    request = ExecutionRequest(AgentRole.PLANNER, AgentOperation.PLAN, SessionLifecycle.START_NEW)

    result = agent_runtime.run_agent_session(
        "pi",
        "plan",
        cwd=tmp_path,
        timeout=30,
        pi_dir=pi_dir,
        execution_request=request,
    )

    assert received["model"] == "IFM/K2-Horizon-0.9B:high"
    assert result.session_binding is not None
    validate_pi_binding(
        result.session_binding,
        cwd=tmp_path,
        role=AgentRole.PLANNER,
        model="IFM/K2-Horizon-0.9B:high",
    )


@pytest.mark.parametrize("helper", ["text", "session", "resume"])
def test_pi_helpers_reject_invalid_defaults_before_admission(
    helper: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid Pi settings must fail before preflight or adapter dispatch."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text("{", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda *_args, **_kwargs: calls.append("admission"),
    )
    monkeypatch.setattr(
        agent_runtime,
        "_run_pi_with_policy",
        lambda **_kwargs: calls.append("adapter"),
    )
    request = (
        ExecutionRequest(
            AgentRole.PR_REVIEWER,
            AgentOperation.PR_REVIEW,
            SessionLifecycle.ONE_SHOT,
        )
        if helper == "text"
        else ExecutionRequest(
            AgentRole.PLANNER,
            AgentOperation.AMEND,
            SessionLifecycle.RESUME_REQUIRED,
        )
        if helper == "resume"
        else ExecutionRequest(
            AgentRole.PLANNER,
            AgentOperation.PLAN,
            SessionLifecycle.START_NEW,
        )
    )

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        if helper == "text":
            agent_runtime.run_agent_text(
                "pi", "plan", cwd=tmp_path, timeout=30, pi_dir=pi_dir, execution_request=request
            )
        elif helper == "session":
            agent_runtime.run_agent_session(
                "pi", "plan", cwd=tmp_path, timeout=30, pi_dir=pi_dir, execution_request=request
            )
        else:
            agent_runtime.resume_agent_session(
                "pi",
                "pi-session",
                "plan",
                cwd=tmp_path,
                timeout=30,
                pi_dir=pi_dir,
                execution_request=request,
            )

    assert calls == []


@pytest.mark.parametrize(
    "model_reference",
    ["", AgentModelSelection("private/custom-model", "default")],
)
def test_resolve_agent_rejects_invalid_pi_defaults_before_admission(
    model_reference: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agent selection must validate Pi defaults before process-backed admission."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text("{", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda *_args, **_kwargs: calls.append("admission"),
    )
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_isolation_adapter",
        lambda *_args, **_kwargs: calls.append("isolation"),
    )

    def record_authentication(*_args: object, **_kwargs: object) -> bool:
        calls.append("authentication")
        return True

    monkeypatch.setattr(
        agent_runtime,
        "is_agent_authenticated",
        record_authentication,
    )

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_agent(
            "pi",
            cwd=tmp_path,
            pi_dir=pi_dir,
            model_references=(model_reference,),
        )

    assert calls == []


def test_resolve_agent_validates_equal_pi_references_with_distinct_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """String equality must not hide a structured Pi default selection."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text("{", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda *_args, **_kwargs: calls.append("admission"),
    )
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_isolation_adapter",
        lambda *_args, **_kwargs: calls.append("isolation"),
    )

    plain_reference = "private/custom-model:default"
    structured_reference = AgentModelSelection("private/custom-model", "default")
    assert plain_reference == structured_reference

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_agent(
            "pi",
            cwd=tmp_path,
            pi_dir=pi_dir,
            model_references=(plain_reference, structured_reference),
        )

    assert calls == []


def test_pi_resume_rejects_a_changed_operator_default(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed Pi default cannot resume a session with another fingerprint."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text(
        '{"defaultProvider":"IFM","defaultModel":"K2-Horizon-0.9B","defaultThinkingLevel":"low"}',
        encoding="utf-8",
    )
    (pi_dir / "settings.json").chmod(0o600)
    binding = create_pi_binding(
        session_id="pi-session-default",
        cwd=tmp_path,
        role=AgentRole.PLANNER,
        model="IFM/K2-Horizon-0.9B:high",
    )
    monkeypatch.setattr(
        agent_runtime,
        "_require_pi_automation_admission",
        lambda _cwd, **_kwargs: None,
    )
    request = ExecutionRequest(
        AgentRole.PLANNER,
        AgentOperation.AMEND,
        SessionLifecycle.RESUME_REQUIRED,
    )

    with pytest.raises(PiSessionBindingError, match="model does not match"):
        agent_runtime.resume_agent_session(
            "pi",
            binding.session_id,
            "amend",
            cwd=tmp_path,
            timeout=30,
            pi_dir=pi_dir,
            execution_request=request,
            resume_binding=binding,
        )


def test_review_aggregate_operation_has_one_read_only_row_per_reviewer_role() -> None:
    """The aggregator reconciles reviews but may not publish, delegate, or widen scope."""
    _assert_aggregate_row(AgentRole.PLAN_REVIEWER)
    _assert_aggregate_row(AgentRole.PR_REVIEWER)


def _assert_aggregate_row(role: AgentRole) -> None:
    policy = resolve_policy(
        ExecutionRequest(
            role=role,
            operation=AgentOperation.REVIEW_AGGREGATE,
            lifecycle=SessionLifecycle.START_NEW,
        )
    )
    assert policy.filesystem is FilesystemMode.CHECKOUT_RO
    assert policy.builtins == frozenset({"read", "grep", "find", "ls"})
    assert policy.skills == frozenset()
    assert policy.subagent is False
    assert policy.network is NetworkMode.PROVIDER_RELAY
    assert policy.permitted_lifecycles == frozenset(
        {SessionLifecycle.START_NEW, SessionLifecycle.RESUME_REQUIRED}
    )


def test_review_aggregate_policy_does_not_weaken_the_reviewer_scope() -> None:
    """The aggregator cannot publish or merge; it adds no write or shell capability."""
    for role, validate_op in (
        (AgentRole.PLAN_REVIEWER, AgentOperation.PLAN_REVIEW),
        (AgentRole.PR_REVIEWER, AgentOperation.REVIEW_VALIDATE),
    ):
        aggregate = resolve_policy(
            ExecutionRequest(
                role=role,
                operation=AgentOperation.REVIEW_AGGREGATE,
                lifecycle=SessionLifecycle.START_NEW,
            )
        )
        validate = resolve_policy(
            ExecutionRequest(
                role=role,
                operation=validate_op,
                lifecycle=SessionLifecycle.START_NEW,
            )
        )
        assert aggregate.builtins == validate.builtins
        assert aggregate.filesystem == validate.filesystem
        assert aggregate.network == validate.network
