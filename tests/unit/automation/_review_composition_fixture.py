"""Test-only helpers for the review composition conformance proof.

The module holds an external composition driver, fake host ports, and a
static import guard. The driver uses the public review contracts and the
public panel controller. It does not use coordinator internals, a production
queue, a journal, a GitHub writer, a label writer, or a recovery owner.

The module is test-only. It is not a production transport.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from hephaestus.automation.review_contracts import (
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewRequest,
    ParticipantReviewResult,
    ReviewAgentExecutor,
    ReviewChangeSet,
    ReviewContractError,
    ReviewPanelPolicy,
    ReviewSourceCapture,
    ReviewSourceSnapshot,
    StageRequest,
    StageResult,
)
from hephaestus.automation.review_panel import ReviewPanel, ReviewPanelError
from hephaestus.automation.review_types import ReviewVerdict

RoundIdFactory = Callable[[ReviewSourceSnapshot], str]
PlanVerdictParser = Callable[[str], ReviewVerdict]
CONFORMANCE_SESSION_EPOCH = "0" * 32

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TEST_MODULE_DIR = Path(__file__).resolve().parent

# Any resolved module with one of these prefixes must stop the guard.
FORBIDDEN_MODULE_PREFIXES: tuple[str, ...] = (
    "hephaestus.automation.pipeline.coordinator_",
    "hephaestus.automation.pipeline.stage_base",
    "hephaestus.automation.pipeline.jobs",
)
FORBIDDEN_MODULE_PARTS: tuple[str, ...] = (
    "worker_queue",
    "completion_queue",
    "session_store",
    "coordinator_session",
    "coordinator_store",
)
# The external driver may not reach code that publishes, labels, or recovers.
AUTHORITY_MODULE_PREFIXES: tuple[str, ...] = (
    "hephaestus.automation.github_api",
    "hephaestus.automation.label_taxonomy",
    "hephaestus.automation.pipeline.stages",
    "hephaestus.automation.pipeline_github",
    "hephaestus.automation.state_labels",
    "hephaestus.git.github",
)
AUTHORITY_MODULE_PARTS: tuple[str, ...] = (
    "publication",
    "publisher",
    "recovery",
    "state_labels",
)
TRANSPORT_MODULE_PARTS: tuple[str, ...] = (
    "nats",
    "keystone",
    "odysseus",
    "agamemnon",
)
NETWORK_MODULES: frozenset[str] = frozenset(
    {"socket", "urllib", "http", "requests", "aiohttp", "httpx", "httpcore"}
)
DYNAMIC_IMPORT_NAMES: frozenset[str] = frozenset({"__import__", "import_module", "machinery"})


class CompositionError(RuntimeError):
    """Report one external composition failure."""


@dataclass
class FakeClock:
    """Return a fixed epoch value and advance only when asked."""

    now: int = 1_000

    def now_epoch_seconds(self) -> int:
        """Return the current fake epoch value."""
        return self.now


class FakeAgentExecutor:
    """Return deterministic participant and aggregate output.

    The executor records every call so a test can compare the call order. It
    never publishes a review and never reads a live source.
    """

    def __init__(self) -> None:
        self.participant_requests: list[ParticipantReviewRequest] = []
        self.aggregation_requests: list[AggregationRequest] = []
        self.calls: list[tuple[str, str]] = []

    def run_participant(
        self,
        request: ParticipantReviewRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> ParticipantReviewResult:
        """Return one deterministic completed participant review."""
        self.participant_requests.append(request)
        self.calls.append(("participant", request.slot.slot_key))
        return ParticipantReviewResult(
            round_id=request.round_id,
            slot_key=request.slot.slot_key,
            session_id=request.session_id,
            source_digest=request.source.content_digest,
            raw_text=f"finding from {request.slot.slot_key}",
            completion_state="completed",
        )

    def run_aggregation(
        self,
        request: AggregationRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> str:
        """Return one deterministic aggregate body from the participants."""
        self.aggregation_requests.append(request)
        self.calls.append(("aggregate", "aggregator"))
        findings = "\n".join(result.raw_text for result in request.participants)
        if request.source.source_kind == "plan":
            return f"{findings}\nstate:plan-no-go"
        return f"NOGO\n{findings}"


class FakeSourceCapture:
    """Return deterministic source snapshots without a live source."""

    def __init__(self) -> None:
        self.captured: list[str] = []

    def capture_plan(self, *, plan_revision: int, snapshot_id: str) -> ReviewSourceSnapshot:
        """Return one deterministic plan snapshot."""
        self.captured.append(snapshot_id)
        digest = "a" * 64
        return ReviewSourceSnapshot(
            source_kind="plan",
            snapshot_id=snapshot_id,
            content_digest=digest,
            plan_revision=plan_revision,
        )

    def capture_pull_request(
        self,
        *,
        base_object_id: str,
        head_object_id: str,
        snapshot_id: str,
    ) -> ReviewSourceSnapshot:
        """Return one deterministic pull-request snapshot."""
        self.captured.append(snapshot_id)
        return ReviewSourceSnapshot(
            source_kind="pull_request",
            snapshot_id=snapshot_id,
            content_digest="b" * 64,
            base_object_id=base_object_id,
            head_object_id=head_object_id,
        )

    def capture_change_set(
        self,
        *,
        base_object_id: str,
        head_object_id: str,
    ) -> ReviewChangeSet:
        """Return one empty deterministic change set."""
        return ReviewChangeSet(changes=(), patch_digest="c" * 64)


class FakeHostPublicationPort:
    """Publish one canonical review with idempotent behavior.

    A repeated publication of the same review identity returns the same
    identity and adds no second publication. The port owns publication, not
    the driver.
    """

    def __init__(self) -> None:
        self.publications: list[CanonicalReview] = []
        self.thread_resolutions: list[tuple[str, ...]] = []
        self._identity_by_review: dict[tuple[str, str], str] = {}

    def publish_canonical_review(self, review: CanonicalReview) -> str:
        """Publish one review and return its stable publication identity."""
        key = (review.round_id, review.source_digest)
        existing = self._identity_by_review.get(key)
        if existing is not None:
            return existing
        identity = f"publication-{len(self.publications) + 1}"
        self._identity_by_review[key] = identity
        self.publications.append(review)
        return identity

    def resolve_review_threads(self, thread_ids: tuple[str, ...]) -> None:
        """Record a thread resolution request."""
        self.thread_resolutions.append(thread_ids)


@dataclass(frozen=True)
class Transcript:
    """Hold one deterministic review-panel call transcript."""

    slot_order: tuple[str, ...]
    participant_session_keys: tuple[str, ...]
    participant_source_digests: tuple[str, ...]
    aggregation_after_all_participants: bool
    canonical_body: str | None
    canonical_stage: str | None
    round_id: str | None
    plan_verdict: str | None
    stage_result_shape: tuple[str, ...]


def serialize_request(
    *,
    request_id: str,
    stage: str,
    policy: ReviewPanelPolicy,
    source: ReviewSourceSnapshot,
    context: str,
) -> dict[str, object]:
    """Build one serialized ``StageRequest`` mapping."""
    request = StageRequest(
        request_id=request_id,
        stage=stage,
        payload={
            "policy": policy.to_dict(),
            "source": source.to_dict(),
            "context": context,
        },
    )
    return request.to_dict()


def make_plan_policy() -> ReviewPanelPolicy:
    """Return one two-reviewer and one-aggregator plan panel policy."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.panels import default_panel

    return default_panel(AgentSpec(agent="claude", model="sonnet", thinking=""))


def make_pr_policy() -> ReviewPanelPolicy:
    """Return one two-reviewer and one-aggregator pull-request policy."""
    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.panels import default_panel

    return default_panel(AgentSpec(agent="codex", model="gpt-5", thinking=""))


def make_plan_source() -> ReviewSourceSnapshot:
    """Return one deterministic plan snapshot."""
    return ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-3-aaaaaaaaaaaaaaaa",
        content_digest="a" * 64,
        plan_revision=3,
    )


def make_pr_source() -> ReviewSourceSnapshot:
    """Return one deterministic pull-request snapshot."""
    return ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id="pr-7-bbbbbbbbbbbbbbbb",
        content_digest="b" * 64,
        base_object_id="c" * 40,
        head_object_id="d" * 40,
    )


class ExternalCompositionDriver:
    """Run one review panel from a serialized request.

    The driver uses the public contracts, the public panel controller, a fake
    agent executor, a fake source port, and a fake host publication port. It
    keeps all state in this object. It never calls GitHub, never writes a
    label, and never creates a queue or a recovery record.
    """

    def __init__(
        self,
        *,
        executor: ReviewAgentExecutor,
        source_capture: ReviewSourceCapture,
        publisher: FakeHostPublicationPort,
        clock: FakeClock,
        round_id_for_source: RoundIdFactory,
        parse_plan_verdict: PlanVerdictParser,
    ) -> None:
        self.executor = executor
        self.source_capture = source_capture
        self.publisher = publisher
        self.clock = clock
        self.round_id_for_source = round_id_for_source
        self.parse_plan_verdict = parse_plan_verdict
        self.slot_order: tuple[str, ...] = ()
        self.participant_sessions: list[str] = []
        self.participant_digests: list[str] = []
        self.aggregation_started_after: int = -1
        self.canonical: CanonicalReview | None = None
        self.result: StageResult | None = None

    def run(self, request_payload: object) -> StageResult:
        """Run one serialized request and return a serialized stage result."""
        try:
            request = StageRequest.from_dict(request_payload)
            data = cast(dict[str, object], request.to_dict()["payload"])
            policy = ReviewPanelPolicy.from_dict(data["policy"])
            source = ReviewSourceSnapshot.from_dict(data["source"])
            context = cast(str, data["context"])
            canonical = self._run_panel(request.stage, policy, source, context)
            publication_id = self.publisher.publish_canonical_review(canonical)
            self.canonical = canonical
            result = StageResult(
                request_id=request.request_id,
                stage=request.stage,
                status="completed",
                payload={
                    "canonical_review": canonical.to_dict(),
                    "publication_id": publication_id,
                    "slot_order": list(self.slot_order),
                },
            )
            self.result = result
            return result
        except (
            ReviewContractError,
            ReviewPanelError,
            CompositionError,
            KeyError,
            TypeError,
        ) as exc:
            return self.failed_result(request_payload, exc)

    def _run_panel(
        self,
        stage: str,
        policy: ReviewPanelPolicy,
        source: ReviewSourceSnapshot,
        context: str,
    ) -> CanonicalReview:
        self.slot_order = tuple(slot.slot_key for slot in policy.reviewers)
        panel = ReviewPanel.start(
            round_id=self.round_id_for_source(source),
            policy=policy,
            source=source,
            context=context,
            now_epoch_seconds=self.clock.now_epoch_seconds(),
            session_epoch=CONFORMANCE_SESSION_EPOCH,
        )
        while True:
            job = panel.next_job(now_epoch_seconds=self.clock.now_epoch_seconds())
            if job is None:
                break
            request = job.request
            if isinstance(request, ParticipantReviewRequest):
                if self.aggregation_started_after >= 0:
                    raise CompositionError("A participant ran after aggregation started.")
                result = self.executor.run_participant(
                    request,
                    deadline_epoch_seconds=job.deadline_epoch_seconds,
                )
                if result.completion_state != "completed":
                    raise CompositionError("A participant review failed.")
                self.participant_sessions.append(result.session_id)
                self.participant_digests.append(result.source_digest)
                panel = panel.accept_participant(result)
                continue
            if not isinstance(request, AggregationRequest):
                raise CompositionError("The panel returned an unknown job request.")
            self.aggregation_started_after = len(self.participant_sessions)
            if len(self.participant_sessions) != len(policy.reviewers):
                raise CompositionError("Aggregation started before every participant.")
            body = self.executor.run_aggregation(
                request,
                deadline_epoch_seconds=job.deadline_epoch_seconds,
            )
            plan_verdict = None
            if source.source_kind == "plan":
                parsed = self.parse_plan_verdict(body)
                if parsed.is_error:
                    raise CompositionError("The aggregate text has no plan-review verdict.")
                plan_verdict = parsed.verdict
            canonical = CanonicalReview(
                stage="plan_review" if source.source_kind == "plan" else "pr_review",
                round_id=panel.round_id,
                source_digest=panel.source.content_digest,
                aggregator_session_id=panel.aggregator_session_key(),
                body=body,
                plan_verdict=plan_verdict,
            )
            panel = panel.accept_aggregate(canonical)
        completed = panel.completed_round
        if completed is None:
            raise CompositionError("The panel completed without a canonical review.")
        return completed

    def failed_result(self, request_payload: object, exc: Exception) -> StageResult:
        """Return one failed stage result with no approval."""
        request_id = "unknown"
        stage = "unknown"
        if isinstance(request_payload, Mapping):
            raw_id = request_payload.get("request_id")
            raw_stage = request_payload.get("stage")
            if isinstance(raw_id, str):
                request_id = raw_id
            if isinstance(raw_stage, str):
                stage = raw_stage
        try:
            return StageResult(
                request_id=request_id,
                stage=stage,
                status="failed",
                payload={"error": type(exc).__name__},
                failure_class="composition_failure",
            )
        except ReviewContractError:
            return StageResult(
                request_id="request",
                stage="plan_review",
                status="failed",
                payload={"error": type(exc).__name__},
                failure_class="composition_failure",
            )

    def transcript(self) -> Transcript:
        """Return the deterministic transcript of the last run."""
        canonical = self.canonical
        return Transcript(
            slot_order=self.slot_order,
            participant_session_keys=tuple(self.participant_sessions),
            participant_source_digests=tuple(self.participant_digests),
            aggregation_after_all_participants=(
                self.aggregation_started_after >= 0
                and self.aggregation_started_after == len(self.slot_order)
            ),
            canonical_body=None if canonical is None else canonical.body,
            canonical_stage=None if canonical is None else canonical.stage,
            round_id=None if canonical is None else canonical.round_id,
            plan_verdict=None if canonical is None else canonical.plan_verdict,
            stage_result_shape=(() if self.result is None else tuple(self.result.to_dict().keys())),
        )


# ---------------------------------------------------------------------------
# Static import guard
# ---------------------------------------------------------------------------


def _module_path(module: str) -> Path | None:
    """Return the file for one module name, or None when it is external."""
    candidate = _REPO_ROOT.joinpath(*module.split("."))
    module_file = candidate.with_suffix(".py")
    if module_file.is_file():
        return module_file
    package_file = candidate / "__init__.py"
    if package_file.is_file():
        return package_file
    return None


def _imported_modules(tree: ast.AST, importer: Path) -> list[str]:
    """Return every imported module name from one syntax tree."""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(_relative_module(node, importer))
    return names


def _relative_module(node: ast.ImportFrom, importer: Path) -> str:
    """Resolve one import statement to an absolute module name."""
    if not node.level:
        return node.module or ""
    package = importer.parent
    for _ in range(node.level - 1):
        package = package.parent
    base = package.relative_to(_REPO_ROOT).parts
    parts = (*base, *((node.module or "").split(".") if node.module else ()))
    return ".".join(part for part in parts if part)


def collect_import_closure(seed_modules: tuple[str, ...]) -> dict[str, Path]:
    """Return the resolved import closure of the seed modules.

    The walk is cycle-safe. It follows only the imports written in each
    resolved module, so the closure is the import graph a caller reaches. A
    ``hephaestus`` import that does not resolve to a file fails closed. A
    future or renamed coordinator module must stop the guard, not disappear.
    """
    closure: dict[str, Path] = {}
    pending = list(seed_modules)
    while pending:
        module = pending.pop()
        if not module or module in closure:
            continue
        path = _module_path(module)
        if path is None:
            if module.split(".")[0] == "hephaestus":
                raise CompositionError(f"unresolved hephaestus import: {module}")
            continue
        closure[module] = path
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for imported in _imported_modules(tree, path):
            top = imported.split(".")[0]
            if top == "hephaestus":
                pending.append(imported)
    return closure


def forbidden_module_findings(closure: Mapping[str, Path]) -> list[str]:
    """Return every resolved module that crosses the forbidden boundary."""
    findings: list[str] = []
    for module in closure:
        if module.startswith(FORBIDDEN_MODULE_PREFIXES):
            findings.append(f"coordinator internal: {module}")
        if any(part in module for part in FORBIDDEN_MODULE_PARTS):
            findings.append(f"queue or session store: {module}")
        if module.startswith(AUTHORITY_MODULE_PREFIXES) or any(
            part in module for part in AUTHORITY_MODULE_PARTS
        ):
            findings.append(f"production authority: {module}")
        base = module.rsplit(".", 1)[-1]
        if any(part in base for part in TRANSPORT_MODULE_PARTS):
            findings.append(f"production transport: {module}")
    return findings


def external_import_names(closure: Mapping[str, Path]) -> set[str]:
    """Return every external top-level module imported by the closure."""
    external: set[str] = set()
    for path in closure.values():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for imported in _imported_modules(tree, path):
            top = imported.split(".")[0]
            if top and top != "hephaestus":
                external.add(top)
    return external


def network_findings(closure: Mapping[str, Path]) -> list[str]:
    """Return every external module that can open a network connection."""
    names = external_import_names(closure)
    return [name for name in sorted(names) if name in NETWORK_MODULES]


def dynamic_import_findings(paths: tuple[Path, ...]) -> list[str]:
    """Return every dynamic import form in the given fixture files.

    ``getattr`` on a module object with a string literal is fail-closed. A
    literal attribute name can bypass a static import scan, so the guard
    treats it as dynamic import machinery.
    """
    findings: list[str] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_aliases = _module_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name in DYNAMIC_IMPORT_NAMES:
                findings.append(f"dynamic import {name} in {path.name}")
                continue
            if name != "getattr" or len(node.args) < 2:
                continue
            attribute = node.args[1]
            if (
                isinstance(attribute, ast.Constant)
                and isinstance(attribute.value, str)
                and _is_module_object(node.args[0], module_aliases)
            ):
                findings.append(f"dynamic getattr attribute in {path.name}")
    return findings


def _module_aliases(tree: ast.AST) -> set[str]:
    """Return every local name that can refer to an imported module."""
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases.add(alias.asname or alias.name)
    return aliases


def _is_module_object(node: ast.expr, module_aliases: set[str]) -> bool:
    """Return whether one expression is an imported module object."""
    if isinstance(node, ast.Name):
        return node.id in module_aliases
    if isinstance(node, ast.Attribute):
        root: ast.expr = node
        while isinstance(root, ast.Attribute):
            root = root.value
        return isinstance(root, ast.Name) and root.id in module_aliases
    return False


def _call_name(node: ast.Call) -> str:
    """Return the simple name of one called function."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def fixture_module_names() -> tuple[str, ...]:
    """Return the external driver module under conformance test.

    The production-backed reference module is deliberately outside this seed.
    It imports the production plan-review stage, so it is the reference path,
    not the external composition.
    """
    return ("tests.unit.automation._review_composition_fixture",)


def fixture_file_paths() -> tuple[Path, ...]:
    """Return the fixture-owned files that the dynamic-import rule checks."""
    return (
        _TEST_MODULE_DIR / "_review_composition_fixture.py",
        _TEST_MODULE_DIR / "_review_composition_reference.py",
        _TEST_MODULE_DIR / "test_review_composition_conformance.py",
    )


def contract_module_names() -> tuple[str, ...]:
    """Return the public contract, panel, and panel-config modules."""
    return (
        "hephaestus.automation.review_contracts",
        "hephaestus.automation.review_panel",
        "hephaestus.automation.panels",
    )
