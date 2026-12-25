"""Shared test doubles for pipeline stage/coordinator tests.

FakeWorkerPool runs jobs synchronously and inline (no threads, no sleeps) so
stage/coordinator tests are deterministic. FakeGitHub is a dict-backed stand-in
for github_api mutators with an append-only mutation_log; its method names and
signatures mirror the real ``hephaestus.automation.github_api`` mutator surface
so later coordinator tests can swap it in without renaming call sites.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
from collections import deque
from collections.abc import Generator
from pathlib import Path
from typing import Any, TypedDict

import pytest

from hephaestus.automation.athena_jobs import AthenaSkillJob, AthenaSkillResult
from hephaestus.automation.operation_deadlines import operation_deadline_after
from hephaestus.automation.pipeline import admission
from hephaestus.automation.pipeline.github_jobs import GitHubJob, GitHubJobRunner
from hephaestus.automation.pipeline.jobs import (
    AgentJob,
    BuildTestJob,
    CompactJob,
    GitJob,
    JobHandle,
    JobResult,
)
from hephaestus.automation.pipeline.queues import CompletionQueue
from hephaestus.automation.pipeline.repo_intake_cleanup import RepoIntakeCleanupFailure
from hephaestus.automation.pipeline.routing import StageName
from hephaestus.automation.pipeline.worker_protocol import (
    AuxiliaryWorker,
    MainWorker,
    WorkerFactory,
)


@pytest.fixture(autouse=True)
def _reset_dependency_facts_cache() -> Generator[None]:
    """Prevent a cached dependency batch from leaking across pipeline tests."""
    admission._dependency_facts_cache.clear()
    yield
    admission._dependency_facts_cache.clear()


@pytest.fixture(autouse=True)
def isolated_host_signing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[dict[str, str]]:
    """Provide an isolated key for tests that exercise real signed Git commits.

    Without this test-local key, those tests depend on a developer's private
    host key and fail closed on a fresh CI worker. Tests that inject their own
    configuration override this fixture with the last-writer-wins rule.

    The fixture also points every git subprocess in the test at a generated
    config file. Raw ``git commit -S`` calls in test setup then sign with the
    fixture key. Without this, such calls read the ambient host config: on a
    clean CI worker no signing key is present and the commit fails closed.
    The system config layer stays readable; host-verification tests read it.
    """
    key_path = tmp_path / "fixture-host-signing-key"
    if not key_path.exists():
        keygen = shutil.which("ssh-keygen") or "/usr/bin/ssh-keygen"
        subprocess.run(
            [keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    config = {
        "user.name": "CI Fixture User",
        "user.email": "ci-fixture@example.invalid",
        "gpg.format": "ssh",
        "user.signingkey": str(key_path),
    }
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.worker_pool_auth_b._read_host_git_signing_config",
        lambda _cwd, *, timeout: config,
    )
    config_path = tmp_path / "fixture-git-config"
    config_path.write_text(
        "[user]\n"
        f"\tname = {config['user.name']}\n"
        f"\temail = {config['user.email']}\n"
        f"\tsigningkey = {key_path}\n"
        "[gpg]\n"
        f"\tformat = {config['gpg.format']}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config_path))
    yield config


class FakeSigningProvider:
    """Supply isolated configuration for tests that do not validate signing."""

    def environment(
        self, cwd: Path, *, timeout: int, private_metadata: bool = False
    ) -> dict[str, str]:
        """Exclude host configuration from the controlled test environment."""
        return {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


class FakeWorkerPool:
    """Synchronous inline stand-in for :class:`WorkerPool`.

    Matches the real constructor signature ``(size, shutdown, completion_q)``
    (all defaulted so tests can construct it bare). ``submit`` completes the
    job immediately on the calling thread and puts ``(handle, result)`` on the
    completion queue — no threads, no sleeps, deterministic ordering.

    Scriptable outcomes (FIFO): :meth:`script` / :meth:`queue_result` /
    :meth:`queue_exception` enqueue outcomes consumed one per ``submit`` in
    order. A scripted ``Exception`` is converted to an error ``JobResult``
    (mirroring how the real pool isolates job failures). When the FIFO is
    empty, a per-job-type ok result is synthesized.
    """

    def __init__(
        self,
        size: int = 1,
        shutdown: threading.Event | None = None,
        completion_q: CompletionQueue | None = None,
        lock_dir: Path | None = None,
        gh_extra_path_root: Path | None = None,
        github_job_runner: GitHubJobRunner | None = None,
    ) -> None:
        """Initialize the fake pool.

        Args:
            size: Accepted for signature parity with WorkerPool; unused.
            shutdown: Accepted for signature parity with WorkerPool; unused.
            completion_q: Queue to drain results to (created if omitted).
            lock_dir: Accepted for signature parity with WorkerPool; unused.
            gh_extra_path_root: Accepted for signature parity; unused.
            github_job_runner: Scriptable executor for closed GitHub jobs.

        """
        self.size = size
        self.shutdown_event = shutdown if shutdown is not None else threading.Event()
        self.completion_q: CompletionQueue = (
            completion_q if completion_q is not None else (queue.Queue())
        )
        self.submitted: list[JobHandle] = []
        self.submitted_claims: list[tuple[str, str]] = []
        self.shutdown_calls = 0
        self.repo_intake_cleanup_calls = 0
        self.repo_intake_cleanup_failures: list[RepoIntakeCleanupFailure] = []
        self._scripted: deque[JobResult | Exception] = deque()
        self.github_job_runner = github_job_runner
        self._wakeup = threading.Event()
        self._saturation = threading.Event()
        self._auxiliary = False

    def script(self, *outcomes: JobResult | Exception) -> None:
        """FIFO-enqueue scripted outcomes for subsequent :meth:`submit` calls."""
        self._scripted.extend(outcomes)

    def queue_result(self, result: JobResult) -> None:
        """FIFO-enqueue a single scripted result."""
        self._scripted.append(result)

    def queue_exception(self, exc: Exception) -> None:
        """FIFO-enqueue an exception, delivered as an error JobResult."""
        self._scripted.append(exc)

    def submit(
        self,
        job: object,
        on_done_state: str | StageName,
        *,
        claim_key: str = "",
        claim_stage: str = "",
    ) -> JobHandle:
        """Execute *job* inline and put its completion on the queue.

        Args:
            job: Frozen job spec (any of the three job types).
            on_done_state: Target stage on completion.
            claim_key: Coordinator item key forwarded to the worker pool.
            claim_stage: Stage queue name forwarded to the worker pool.

        Returns:
            The JobHandle also recorded in :attr:`submitted`.

        """
        if not isinstance(
            job, (AgentJob, BuildTestJob, GitJob, GitHubJob, CompactJob, AthenaSkillJob)
        ):
            raise TypeError("test worker received an unsupported job")
        if self._auxiliary and not (
            (isinstance(job, AthenaSkillJob) and job.request.kind == "learn")
            or (
                isinstance(job, GitJob)
                and job.op in {"remove_worktree", "cleanup_impl_lane", "release_branch_reservation"}
            )
        ):
            raise TypeError("test auxiliary lane received a main-lane job")
        handle = JobHandle(job=job, on_done_state=on_done_state)
        self.submitted.append(handle)
        self.submitted_claims.append((claim_key, claim_stage))
        if self._scripted:
            outcome: JobResult | Exception = self._scripted.popleft()
        elif isinstance(job, GitHubJob):
            if self.github_job_runner is None:
                raise AssertionError("GitHubJob requires a scripted runner")
            try:
                outcome = JobResult(
                    ok=True,
                    value=self.github_job_runner.run(
                        job,
                        shutdown=self.shutdown_event,
                        deadline_s=operation_deadline_after(self.github_job_runner.gh_timeout),
                    ),
                )
            except Exception as error:
                outcome = error
        else:
            outcome = self._default_result(job)
        if isinstance(outcome, Exception):
            outcome = JobResult(
                ok=False,
                error=f"{type(outcome).__name__}: {outcome!s}",
            )
        elif (
            isinstance(job, AthenaSkillJob)
            and outcome.ok
            and not isinstance(outcome.value, AthenaSkillResult)
        ):
            if job.request.kind == "learn":
                outcome = JobResult(
                    ok=True,
                    value=AthenaSkillResult(
                        kind="learn",
                        receipt={"fake": True},
                        delivery_receipt={
                            "commit_sha": "a" * 40,
                            "readback_head_sha": "a" * 40,
                            "pr_url": "https://github.com/acme/Mnemosyne/pull/1",
                            "pr_number": 1,
                            "local_only": False,
                        },
                    ),
                )
            else:
                outcome = JobResult(
                    ok=True,
                    value=AthenaSkillResult(
                        kind="advise",
                        context=str(outcome.value or ""),
                        receipt={"fake": True},
                    ),
                )
        if isinstance(job, GitJob) and job.op in {"clone", "sync_checkout"} and outcome.ok:
            Path(job.kwargs["dest"]).mkdir(parents=True, exist_ok=True)
        try:
            self.completion_q.put_nowait((handle, outcome))
        except queue.Full:
            self._saturation.set()
        self._wakeup.set()
        return handle

    @staticmethod
    def _default_result(
        job: AgentJob | BuildTestJob | GitJob | CompactJob | AthenaSkillJob,
    ) -> JobResult:
        """Synthesize a per-job-type ok result when nothing is scripted."""
        if isinstance(job, AthenaSkillJob):
            if job.request.kind == "learn":
                return JobResult(
                    ok=True,
                    value=AthenaSkillResult(
                        kind="learn",
                        receipt={"fake": True},
                        delivery_receipt={
                            "commit_sha": "a" * 40,
                            "readback_head_sha": "a" * 40,
                            "pr_url": "https://github.com/acme/Mnemosyne/pull/1",
                            "pr_number": 1,
                            "local_only": False,
                        },
                    ),
                )
            return JobResult(
                ok=True,
                value=AthenaSkillResult(
                    kind="advise",
                    context="fake agent output",
                    receipt={"fake": True},
                ),
            )
        if isinstance(job, AgentJob):
            return JobResult(ok=True, value="fake agent output")
        if isinstance(job, BuildTestJob):
            return JobResult(ok=True, value=0)
        if isinstance(job, CompactJob):
            return JobResult(ok=True, value=True)
        # GitJob: mirror the real _dispatch_git_op value semantics so
        # coordinator tests reading result.value see the same shapes —
        # rebase reports clean-rebase True, commit_push reports changed True.
        if job.op in ("rebase", "commit_push"):
            return JobResult(ok=True, value=True)
        if job.op == "sync_checkout":
            return JobResult(ok=True, value="a" * 40)
        if job.op == "prepare_intake":
            caller_root = Path(str(job.kwargs.get("caller_root") or ""))
            intake_path = caller_root.parent / f".{caller_root.name}-intake" / "worktree"
            common_dir = caller_root / ".git"
            common_dir.mkdir(parents=True, exist_ok=True)
            intake_path.mkdir(parents=True, exist_ok=True)
            (intake_path / ".git").write_text("gitdir: fake\n", encoding="utf-8")
            return JobResult(
                ok=True,
                value={
                    "schema_version": 3,
                    "repository": job.kwargs.get("repo", ""),
                    "repository_identity": "fake:repo",
                    "ownership_key": "fake:repo:intake:fake-launch",
                    "common_dir": str(common_dir),
                    "path": str(intake_path),
                    "state_root": str(intake_path.parent),
                    "default_branch": "main",
                    "revision": "a" * 40,
                    "generation": 1,
                    "launch_identity": "fake-launch",
                    "detached": True,
                    "branch": None,
                },
            )
        if job.op == "verify_pr_review_checkout":
            return JobResult(ok=True, value={"ready": True, "diff": "checkout diff"})
        return JobResult(ok=True)

    def set_completion_notifiers(
        self, *, wakeup: threading.Event, saturation: threading.Event
    ) -> None:
        """Set the bounded channel's control signals."""
        self._wakeup = wakeup
        self._saturation = saturation

    def run_cleanup_git(self, job: GitJob) -> JobResult:
        """Complete one test cleanup job."""
        return self._default_result(job)

    def factory(
        self, *, size: int, shutdown: threading.Event, completion_q: CompletionQueue
    ) -> FakeWorkerPool:
        """Bind this test lane to its coordinator-owned channel."""
        self.size = size
        self.shutdown_event = shutdown
        self.completion_q = completion_q
        return self

    def shutdown(self, *, mark_interrupted: bool = True) -> None:
        """Match real-pool cancellation and ordinary-teardown semantics."""
        self.shutdown_calls += 1
        if mark_interrupted:
            self.shutdown_event.set()

    def cleanup_repo_intakes(self) -> list[RepoIntakeCleanupFailure]:
        """Record terminal launch-intake cleanup for the test lane."""
        self.repo_intake_cleanup_calls += 1
        return list(self.repo_intake_cleanup_failures)


class WorkerFactories(TypedDict):
    """Factory arguments for two separate coordinator lanes."""

    pool_factory: WorkerFactory[MainWorker]
    auxiliary_pool_factory: WorkerFactory[AuxiliaryWorker]


def fake_worker_factories(
    main: FakeWorkerPool | None = None, auxiliary: FakeWorkerPool | None = None
) -> WorkerFactories:
    """Use separate lanes that can share a test's ordered outcomes."""
    main = main if main is not None else FakeWorkerPool()
    if auxiliary is None:
        auxiliary = FakeWorkerPool()
        auxiliary._scripted = main._scripted
        auxiliary.submitted = main.submitted
        auxiliary.submitted_claims = main.submitted_claims
    auxiliary._auxiliary = True
    return {"pool_factory": main.factory, "auxiliary_pool_factory": auxiliary.factory}


class FakeGitHub:
    """Dict-backed GitHub state with an append-only ``mutation_log``.

    Method names and signatures mirror the real
    ``hephaestus.automation.github_api`` mutators the pipeline stages call
    (``gh_issue_add_labels``, ``gh_issue_remove_labels``, ``gh_create_label``,
    ``gh_issue_comment``, ``gh_issue_upsert_comment``,
    ``gh_issue_create``, ``gh_issue_delete_comment``, ``gh_pr_create``,
    ``gh_pr_review_post``, ``gh_pr_update_review_comment``), so coordinator
    tests can inject this double without adapting call sites.
    """

    def __init__(self) -> None:
        """Initialize empty GitHub state."""
        self.labels: dict[int, set[str]] = {}
        self.defined_labels: dict[str, dict[str, str]] = {}
        self.comments: dict[int, list[Any]] = {}
        self.issues: dict[int, dict[str, Any]] = {}
        self.prs: dict[int, dict[str, Any]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.mutation_log: list[tuple[str, tuple[Any, ...]]] = []
        self._next_issue = 900
        self._next_pr = 1000

    def _log(self, name: str, *args: Any) -> None:
        self.mutation_log.append((name, args))

    # -- label mutators ----------------------------------------------------
    def gh_create_label(self, name: str, color: str = "ededed", description: str = "") -> None:
        """Mirror github_api.gh_create_label."""
        self.defined_labels[name] = {"color": color, "description": description}
        self._log("gh_create_label", name)

    def gh_issue_add_labels(self, issue_number: int, labels: list[str]) -> None:
        """Mirror github_api.gh_issue_add_labels."""
        self.labels.setdefault(issue_number, set()).update(labels)
        self._log("gh_issue_add_labels", issue_number, tuple(labels))

    def gh_issue_remove_labels(self, issue_number: int, labels: list[str]) -> None:
        """Mirror github_api.gh_issue_remove_labels."""
        self.labels.setdefault(issue_number, set()).difference_update(labels)
        self._log("gh_issue_remove_labels", issue_number, tuple(labels))

    # -- issue/comment mutators --------------------------------------------
    def gh_issue_comment(self, issue_number: int, body: str) -> None:
        """Mirror github_api.gh_issue_comment."""
        self.comments.setdefault(issue_number, []).append(body)
        self._log("gh_issue_comment", issue_number)

    def gh_issue_upsert_comment(self, issue_number: int, marker_prefix: str, body: str) -> int:
        """Mirror github_api.gh_issue_upsert_comment (returns a comment id)."""
        comments = self.comments.setdefault(issue_number, [])
        matches = [i for i, value in enumerate(comments) if value.startswith(marker_prefix)]
        if matches:
            keep = matches[-1]
            comments[keep] = body
            for index in reversed(matches[:-1]):
                del comments[index]
        else:
            comments.append(body)
        self._log("gh_issue_upsert_comment", issue_number, marker_prefix)
        return len(self.comments[issue_number])

    def gh_issue_create(self, title: str, body: str, labels: list[str] | None = None) -> int:
        """Mirror github_api.gh_issue_create (returns the new issue number)."""
        self._next_issue += 1
        self.issues[self._next_issue] = {"title": title, "body": body, "state": "OPEN"}
        if labels:
            self.labels.setdefault(self._next_issue, set()).update(labels)
        self._log("gh_issue_create", self._next_issue)
        return self._next_issue

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> int:
        """Mirror the coordinator-neutral issue create helper."""
        return self.gh_issue_create(title, body, labels)

    def issues_with_marker(self, marker: str) -> list[dict[str, Any]]:
        """Return every fake issue whose body begins with the exact marker."""
        return [
            {"number": issue_number, **issue}
            for issue_number, issue in self.issues.items()
            if isinstance(issue, dict) and str(issue.get("body") or "").startswith(marker)
        ]

    def issue_with_marker(self, marker: str) -> dict[str, Any] | None:
        """Return the unique fake issue whose body begins with the exact marker."""
        matches = self.issues_with_marker(marker)
        if not matches:
            return None
        if len(matches) > 1:
            raise RuntimeError("issue marker matched multiple repository issues")
        return matches[0]

    def gh_issue_delete_comment(self, comment_id: int) -> None:
        """Mirror github_api.gh_issue_delete_comment."""
        self._log("gh_issue_delete_comment", comment_id)

    # -- PR + review mutators ------------------------------------------------
    def gh_pr_create(
        self,
        branch: str,
        title: str,
        body: str,
        auto_merge: bool = False,
        base: str = "main",
    ) -> int:
        """Mirror github_api.gh_pr_create (returns the new PR number)."""
        self._next_pr += 1
        self.prs[self._next_pr] = {
            "branch": branch,
            "title": title,
            "body": body,
            "auto_merge": auto_merge,
            "base": base,
        }
        self._log("gh_pr_create", self._next_pr, branch)
        return self._next_pr

    def gh_pr_review_post(
        self,
        pr_number: int,
        comments: list[dict[str, Any]],
        summary: str,
        event: str = "COMMENT",
        dry_run: bool = False,
        dedupe_existing: bool = False,
    ) -> list[str]:
        """Mirror github_api.gh_pr_review_post (returns fake thread ids)."""
        del dedupe_existing  # signature parity only
        if dry_run:
            return []
        review = {"comments": comments, "summary": summary, "event": event}
        self.reviews.setdefault(pr_number, []).append(review)
        self._log("gh_pr_review_post", pr_number, event)
        return [f"thread-{pr_number}-{i}" for i in range(len(comments))]

    def gh_pr_update_review_comment(self, comment_node_id: str, body: str) -> None:
        """Mirror github_api.gh_pr_update_review_comment."""
        del body  # state not modelled; the log entry is the observable
        self._log("gh_pr_update_review_comment", comment_node_id)


@pytest.fixture
def fake_github() -> FakeGitHub:
    """Fresh FakeGitHub instance for each test."""
    return FakeGitHub()


@pytest.fixture
def completion_q() -> CompletionQueue:
    """Fresh completion queue for tests."""
    return queue.Queue()


@pytest.fixture
def fake_pool(completion_q: CompletionQueue) -> FakeWorkerPool:
    """Fresh FakeWorkerPool wired to the shared completion queue."""
    return FakeWorkerPool(completion_q=completion_q)


def claim_test_item(coordinator: Any, item: Any) -> Any:
    """Admit and claim an item before a direct coordinator operation."""
    if id(item) in coordinator._leases:
        return item
    queued = coordinator.queues[item.stage].snapshot()
    if item not in queued:
        assert coordinator._push_item(item, item.stage, enter=False)
        queued = coordinator.queues[item.stage].snapshot()
    assert coordinator._claim_item(item.stage, index=queued.index(item)) is item
    return item


def script_source_passes(
    coordinator: Any, monkeypatch: pytest.MonkeyPatch, passes: list[list[Any]]
) -> None:
    """Supply fixture rows through the coordinator's bounded repository cursor."""
    from hephaestus.automation.pipeline.coordinator_types import _ActiveRepoIssueSource
    from hephaestus.automation.pipeline.stages.repo import RepoIssueSource

    remaining = deque(passes)
    entries: dict[int, Any] = {}

    def begin(repos: list[str]) -> None:
        coordinator._repo_entry_source = None
        entries.clear()
        entries.update(
            (int(entry.identifier), entry) for entry in (remaining.popleft() if remaining else [])
        )
        if entries:
            repo = repos[0] if repos else coordinator.config.repos[0]
            source = RepoIssueSource(metadata=iter({"number": number} for number in entries))
            coordinator._repo_issue_sources.append(_ActiveRepoIssueSource(repo, source))

    def classify(repo: str, source: Any, number: int, github: Any) -> Any:
        return entries[number]

    monkeypatch.setattr(coordinator, "_begin_repo_entry_source", begin)
    monkeypatch.setattr(coordinator, "_classify_repo_issue_entry", classify)
