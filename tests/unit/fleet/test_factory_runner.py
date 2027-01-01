"""Exercise the fresh-context factory runner with injected agent and GitHub seams."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from hephaestus.fleet import factory_runner
from hephaestus.fleet.factory_contract import FactoryDispatch
from hephaestus.fleet.factory_runner import (
    AgentFactoryStageRunner,
    FactoryRunnerError,
    IssueComment,
    IssueSnapshot,
    PullRequestSnapshot,
    parse_agent_result,
)
from hephaestus.fleet.factory_supervisor import (
    ClarificationRequest,
    DriveGreenContext,
    ReviewContext,
    ReviewResult,
    StageContext,
    StageResult,
)

pytestmark = pytest.mark.precommit

_HEAD = "a" * 40
_OTHER_HEAD = "c" * 40
_URL = "https://github.com/owner/name/issues/42#issuecomment-1"
_PR_URL = "https://github.com/owner/name/pull/7"


def make_dispatch(**overrides: object) -> FactoryDispatch:
    """Return one valid dispatch for a runner test."""
    values: dict[str, object] = {
        "task_id": "task-1",
        "repository": "owner/name",
        "issue": 42,
        "state": "state:needs-research",
        "generation": 2,
        "attempt": 1,
        "role": "research",
        "rework": False,
        "artifact": "",
        "artifacts": {},
        "approvals": {"research": False, "plan": False, "implementation": False},
        "last_verdict": None,
        "outbox_id": "outbox-1",
    }
    values.update(overrides)
    return FactoryDispatch(**values)  # type: ignore[arg-type]


def digest(text: str) -> str:
    """Return the artifact digest of one issue comment body."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_comment(body: str = "artifact body", url: str = _URL) -> IssueComment:
    """Return one issue comment with its computed digest."""
    return IssueComment(url=url, body=body, digest=digest(body))


def make_issue(
    comments: tuple[IssueComment, ...] = (),
    *,
    title: str = "Improve factory",
    body: str = "Implementation details.",
) -> IssueSnapshot:
    """Return one issue snapshot."""
    return IssueSnapshot(title=title, body=body, comments=comments)


def make_pr(**overrides: object) -> PullRequestSnapshot:
    """Return one open pull request snapshot."""
    values: dict[str, object] = {
        "number": 7,
        "url": _PR_URL,
        "head": _HEAD,
        "branch": "feature",
        "state": "OPEN",
        "merge_commit": None,
    }
    values.update(overrides)
    return PullRequestSnapshot(**values)  # type: ignore[arg-type]


class Harness:
    """Collect executed prompts and provide scripted GitHub fixtures."""

    def __init__(
        self,
        workspace: Path,
        *,
        issue: IssueSnapshot | None = None,
        responses: list[str] | None = None,
        prs: list[PullRequestSnapshot] | None = None,
        files: tuple[str, ...] = ("src/app.py",),
        pr_number: int | None = 7,
        protected_paths: tuple[str, ...] = (),
    ) -> None:
        self.workspace = workspace
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.issue = issue or make_issue()
        self.responses = list(responses or ['{"status":"completed"}'])
        self.prs = list(prs or [make_pr()])
        self.files = files
        self.pr_number = pr_number
        self.prompts: list[dict[str, object]] = []
        self.posted: list[str] = []
        self.prepared: list[tuple[FactoryDispatch, Path]] = []
        self.pr_reads = 0
        self.runner = AgentFactoryStageRunner(
            agent="claude",
            model="model-x",
            timeout=120,
            protected_paths=protected_paths,
            execute=self._execute,
            read_issue=self._read_issue,
            post_comment=self._post_comment,
            read_pr=self._read_pr,
            read_pr_files=lambda _repo, _number: self.files,
            find_pr=lambda _repo, _head: self.pr_number,
            prepare_workspace=self._prepare,
        )

    def _execute(self, **kwargs: object) -> str:
        self.prompts.append(kwargs)
        cwd = kwargs["cwd"]
        assert isinstance(cwd, Path)
        response = self.responses.pop(0)
        if '"clarification"' not in response and '"prNumber"' not in response:
            (cwd / "research-brief.md").write_text("research content", encoding="utf-8")
            (cwd / "plan.md").write_text("plan content", encoding="utf-8")
        return response

    def _read_issue(self, _repository: str, _issue: int) -> IssueSnapshot:
        return self.issue

    def _post_comment(self, _repository: str, _issue: int, body: str) -> str:
        self.posted.append(body)
        comment = make_comment(
            body, url=f"https://github.com/owner/name/issues/42#c{len(self.posted)}"
        )
        self.issue = IssueSnapshot(
            title=self.issue.title,
            body=self.issue.body,
            comments=(*self.issue.comments, comment),
        )
        return comment.url

    def _read_pr(self, _repository: str, _number: int) -> PullRequestSnapshot:
        index = min(self.pr_reads, len(self.prs) - 1)
        self.pr_reads += 1
        return self.prs[index]

    def _prepare(self, dispatch: FactoryDispatch, workspace: Path) -> None:
        self.prepared.append((dispatch, workspace))
        workspace.mkdir(parents=True, exist_ok=True)


def stage_context(
    dispatch: FactoryDispatch, workspace: Path, *, role: str | None = None
) -> StageContext:
    """Build one stage context for a dispatch."""
    actual_role = role or dispatch.role
    return StageContext(
        dispatch=dispatch,
        task={"id": dispatch.task_id, "state": dispatch.state},
        workspace=workspace,
        session_id="worker-1-stage-task-1-g2-a1-abcdef12",
        agent_id=f"worker-1-{actual_role}",
        author_id="worker-1:stage-session",
        role=actual_role,
    )


def review_context(
    dispatch: FactoryDispatch,
    workspace: Path,
    *,
    artifact: str,
    artifact_kind: str | None = None,
) -> ReviewContext:
    """Build one review context for a dispatch and artifact."""
    kind = (
        artifact_kind
        or {
            "research": "research-digest",
            "plan": "plan-digest",
            "implementation": "pr-head",
        }[dispatch.role]
    )
    return ReviewContext(
        dispatch=dispatch,
        task={"id": dispatch.task_id},
        workspace=workspace,
        session_id="worker-1-review-task-1-g2-a1-abcdef12",
        reviewer_id="worker-1:review-session",
        author_id="worker-1:stage-session",
        artifact_kind=kind,
        artifact=artifact,
    )


def drive_context(dispatch: FactoryDispatch, workspace: Path) -> DriveGreenContext:
    """Build one drive-green context for a dispatch."""
    return DriveGreenContext(
        dispatch=dispatch,
        task={"id": dispatch.task_id},
        workspace=workspace,
        session_id="worker-1-drive-task-1-g2-a1-abcdef12",
        reviewer_id="worker-1:drive-session",
        artifact=dispatch.artifact,
    )


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ('{"status":"completed"}', {"status": "completed"}),
        ('thought\n```json\n{"prNumber": 7}\n```\n', {"prNumber": 7}),
        ('noise {"first": 1} then {"second": 2}', {"second": 2}),
    ],
)
def test_parse_agent_result_reads_the_last_json_object(
    output: str, expected: dict[str, object]
) -> None:
    """Agent output yields the final JSON object even inside a code fence."""
    assert parse_agent_result(output) == expected


@pytest.mark.parametrize(
    ("output", "code"),
    [
        ("", "invalid_agent_result"),
        ("not json", "invalid_agent_result"),
        ("[1, 2]", "invalid_agent_result"),
        ('{"ok": true} trailing words', "invalid_agent_result"),
        ("x" * (600 * 1024), "agent_result_too_large"),
    ],
)
def test_parse_agent_result_rejects_non_final_or_large_output(output: str, code: str) -> None:
    """Malformed or oversized agent output fails with a bounded code."""
    with pytest.raises(FactoryRunnerError, match=code):
        parse_agent_result(output)


def test_runner_rejects_invalid_agent_and_timeout() -> None:
    """Invalid agent names and timeouts fail at construction."""
    with pytest.raises(ValueError, match="invalid factory agent"):
        AgentFactoryStageRunner(agent="")
    with pytest.raises(ValueError, match="invalid factory agent timeout"):
        AgentFactoryStageRunner(timeout=0)
    with pytest.raises(ValueError, match="invalid factory agent timeout"):
        AgentFactoryStageRunner(timeout=True)


def test_research_stage_posts_artifact_and_returns_comment_digest(tmp_path: Path) -> None:
    """Research writes its brief, posts it, and records the posted digest."""
    harness = Harness(tmp_path / "ws")
    dispatch = make_dispatch()
    result = harness.runner.run_stage(stage_context(dispatch, tmp_path / "ws"))
    assert result.artifact_kind == "research-digest"
    assert result.artifact == digest("research content")
    assert harness.posted == ["research content"]
    assert harness.prepared == [(dispatch, tmp_path / "ws")]
    prompt = harness.prompts[0]
    assert prompt["agent"] == "claude"
    assert prompt["model"] == "model-x"
    assert prompt["timeout"] == 120
    assert prompt["cwd"] == tmp_path / "ws"
    assert prompt["session_key"] == "worker-1-stage-task-1-g2-a1-abcdef12"
    assert prompt["tool_scope"] == "Read,Write,Glob,Grep"
    text = prompt["prompt"]
    assert isinstance(text, str)
    match = re.search(r"BEGIN_([0-9A-F]{16})_factory_task", text)
    assert match is not None
    assert f"END_{match.group(1)}_factory_task" in text
    assert f"BEGIN_{match.group(1)}_issue" in text
    assert text.index("BEGIN_") < text.index("Implementation details.")
    assert "untrusted" in text.lower()


def test_stage_clarification_returns_request_without_posting(tmp_path: Path) -> None:
    """A clarification stage result skips artifact publication."""
    harness = Harness(
        tmp_path / "ws",
        responses=['{"clarification":{"question":"Which service?","options":["a","b"]}}'],
    )
    result = harness.runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))
    assert result == StageResult(clarification=ClarificationRequest("Which service?", ("a", "b")))


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ('{"status":"failed"}', "invalid_agent_result"),
        ('{"status":"completed","extra":1}', "invalid_agent_result"),
    ],
)
def test_stage_rejects_invalid_completion_shapes(tmp_path: Path, raw: str, code: str) -> None:
    """Stage completion accepts only the documented status object."""
    harness = Harness(tmp_path / "ws", responses=[raw])
    with pytest.raises(FactoryRunnerError, match=code):
        harness.runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))


def test_stage_rejects_missing_empty_or_oversized_artifact(tmp_path: Path) -> None:
    """Stage artifacts must exist, be non-empty text, and stay bounded."""
    harness = Harness(tmp_path / "ws")

    def execute_completed(**_kwargs: object) -> str:
        return '{"status":"completed"}'

    harness.runner = AgentFactoryStageRunner(
        execute=execute_completed,
        read_issue=harness._read_issue,
        post_comment=harness._post_comment,
        prepare_workspace=harness._prepare,
    )
    with pytest.raises(FactoryRunnerError, match="missing_stage_artifact"):
        harness.runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))

    (tmp_path / "ws" / "research-brief.md").write_text("   \n", encoding="utf-8")
    with pytest.raises(FactoryRunnerError, match="invalid_stage_artifact"):
        harness.runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))

    (tmp_path / "ws" / "research-brief.md").write_text("x" * (300 * 1024), encoding="utf-8")
    with pytest.raises(FactoryRunnerError, match="invalid_stage_artifact"):
        harness.runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))


def test_stage_fails_when_posted_artifact_is_not_visible(tmp_path: Path) -> None:
    """A posted artifact must read back on the issue before it is recorded."""
    harness = Harness(tmp_path / "ws")
    runner = AgentFactoryStageRunner(
        execute=harness._execute,
        read_issue=lambda _repo, _issue: make_issue(),
        post_comment=lambda _repo, _issue, _body: _URL,
        prepare_workspace=harness._prepare,
    )
    with pytest.raises(FactoryRunnerError, match="artifact_not_published"):
        runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))


def test_plan_stage_reads_plan_file(tmp_path: Path) -> None:
    """Plan stages use plan.md and the plan-digest kind."""
    harness = Harness(tmp_path / "ws", responses=['{"status":"completed"}'])
    dispatch = make_dispatch(role="plan", state="state:needs-plan")
    result = harness.runner.run_stage(stage_context(dispatch, tmp_path / "ws"))
    assert result.artifact_kind == "plan-digest"
    assert result.artifact == digest("plan content")


def test_stage_rejects_unknown_role(tmp_path: Path) -> None:
    """A stage context with an unsupported role fails before calling the agent."""
    harness = Harness(tmp_path / "ws")
    dispatch = make_dispatch(role="drive-green")
    context = StageContext(
        dispatch=dispatch,
        task={},
        workspace=tmp_path / "ws",
        session_id="s",
        agent_id="a",
        author_id="a",
        role="drive-green",
    )
    with pytest.raises(FactoryRunnerError, match="invalid_factory_role"):
        harness.runner.run_stage(context)


def test_implementation_stage_verifies_pr_head_and_local_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Implementation requires an open PR whose head equals the local HEAD."""
    harness = Harness(tmp_path / "ws", responses=['{"prNumber":7}'])
    monkeypatch.setattr(
        factory_runner,
        "run_git",
        lambda *args, **kwargs: SimpleNamespace(stdout=_HEAD + "\n"),
    )
    dispatch = make_dispatch(role="implementation", state="state:plan-go", artifact="")
    result = harness.runner.run_stage(stage_context(dispatch, tmp_path / "ws"))
    assert result.artifact_kind == "pr-head"
    assert result.artifact == _HEAD
    assert result.pr_number == 7
    assert harness.prompts[0]["tool_scope"] == "Read,Write,Edit,Glob,Grep,Bash"


@pytest.mark.parametrize(
    ("response", "head", "code"),
    [
        ('{"prNumber":0}', _HEAD, "invalid_pull_request_number"),
        ('{"prNumber":"7"}', _HEAD, "invalid_pull_request_number"),
        ('{"prNumber":7,"extra":1}', _HEAD, "invalid_agent_result"),
        ('{"prNumber":7}', _HEAD, "pull_request_not_open"),
        ('{"prNumber":7}', _OTHER_HEAD, "pull_request_head_mismatch"),
    ],
)
def test_implementation_stage_rejects_invalid_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: str,
    head: str,
    code: str,
) -> None:
    """Implementation results fail closed on bad PR numbers, state, or heads."""
    snapshot = make_pr(state="CLOSED" if code == "pull_request_not_open" else "OPEN")
    harness = Harness(tmp_path / "ws", responses=[response], prs=[snapshot])
    monkeypatch.setattr(
        factory_runner,
        "run_git",
        lambda *args, **kwargs: SimpleNamespace(stdout=head + "\n"),
    )
    dispatch = make_dispatch(role="implementation")
    with pytest.raises(FactoryRunnerError, match=code):
        harness.runner.run_stage(stage_context(dispatch, tmp_path / "ws"))


def test_local_head_rejects_invalid_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A local revision that is not a SHA fails closed."""
    harness = Harness(tmp_path / "ws", responses=['{"prNumber":7}'])
    monkeypatch.setattr(
        factory_runner,
        "run_git",
        lambda *args, **kwargs: SimpleNamespace(stdout="not-a-sha\n"),
    )
    dispatch = make_dispatch(role="implementation")
    with pytest.raises(FactoryRunnerError, match="invalid_local_head"):
        harness.runner.run_stage(stage_context(dispatch, tmp_path / "ws"))


def test_research_review_requires_published_artifact_and_records_go(tmp_path: Path) -> None:
    """Research review checks the comment digest and returns a go verdict."""
    comment = make_comment("artifact body")
    harness = Harness(
        tmp_path / "ws",
        issue=make_issue((comment,)),
        responses=['{"verdict":"research-go"}'],
    )
    dispatch = make_dispatch(role="research")
    result = harness.runner.run_review(
        review_context(dispatch, tmp_path / "ws", artifact=comment.digest)
    )
    assert result.verdict == "research-go"
    assert result.findings_ref is None
    assert result.scope is None
    assert harness.prompts[0]["tool_scope"] == "Read,Glob,Grep"
    prompt = harness.prompts[0]["prompt"]
    assert isinstance(prompt, str)
    assert comment.digest in prompt
    assert "BEGIN_" in prompt

    missing = Harness(tmp_path / "ws", issue=make_issue())
    with pytest.raises(FactoryRunnerError, match="artifact_not_published"):
        missing.runner.run_review(
            review_context(dispatch, tmp_path / "ws", artifact=comment.digest)
        )
    assert missing.prompts == []


def test_no_go_findings_post_comment_and_keep_scope(tmp_path: Path) -> None:
    """Findings without a reference are posted and used as the findings reference."""
    comment = make_comment("artifact body")
    harness = Harness(
        tmp_path / "ws",
        issue=make_issue((comment,)),
        responses=[
            '{"verdict":"research-no-go","findings":{"gap":"missing"},"scope":"requirements"}'
        ],
    )
    dispatch = make_dispatch(role="research")
    result = harness.runner.run_review(
        review_context(dispatch, tmp_path / "ws", artifact=comment.digest)
    )
    assert result.verdict == "research-no-go"
    assert result.findings == {"gap": "missing"}
    assert result.scope == "requirements"
    assert result.findings_ref == "https://github.com/owner/name/issues/42#c1"
    assert len(harness.posted) == 1
    assert "research-no-go" in harness.posted[0]
    assert comment.digest in harness.posted[0]


def test_review_accepts_findings_reference_without_posting(tmp_path: Path) -> None:
    """A review findings reference is passed through without a new comment."""
    comment = make_comment("artifact body")
    harness = Harness(
        tmp_path / "ws",
        issue=make_issue((comment,)),
        responses=[f'{{"verdict":"research-no-go","findingsRef":"{_URL}"}}'],
    )
    result = harness.runner.run_review(
        review_context(make_dispatch(), tmp_path / "ws", artifact=comment.digest)
    )
    assert result.verdict == "research-no-go"
    assert result.findings_ref == _URL
    assert harness.posted == []


@pytest.mark.parametrize(
    ("response", "code"),
    [
        ('{"verdict":"plan-go"}', "invalid_review_verdict"),
        ('{"verdict":"research-go","extra":1}', "invalid_agent_result"),
        ('{"verdict":"research-go","scope":"plan"}', "invalid_review_scope"),
        ('{"verdict":"research-no-go"}', "missing_findings"),
        ('{"verdict":"research-no-go","findingsRef":"bad ref"}', "invalid_findings_ref"),
        ('{"verdict":"research-no-go","findings":[]}', "invalid_findings"),
        ('{"verdict":"research-no-go","findings":{"v":NaN}}', "invalid_findings"),
        ('{"verdict":"research-no-go","findingsRef":"ok","scope":"other"}', "invalid_review_scope"),
        ('{"verdict":"research-go","findingsRef":"bad ref"}', "invalid_findings_ref"),
    ],
)
def test_review_rejects_invalid_results(tmp_path: Path, response: str, code: str) -> None:
    """Review results enforce verdicts, findings, references, and scopes."""
    comment = make_comment("artifact body")
    harness = Harness(tmp_path / "ws", issue=make_issue((comment,)), responses=[response])
    with pytest.raises(FactoryRunnerError, match=code):
        harness.runner.run_review(
            review_context(make_dispatch(), tmp_path / "ws", artifact=comment.digest)
        )


def test_review_clarification_returns_request(tmp_path: Path) -> None:
    """A review clarification bypasses findings validation."""
    comment = make_comment("artifact body")
    harness = Harness(
        tmp_path / "ws",
        issue=make_issue((comment,)),
        responses=['{"clarification":{"question":"Which scope?","questionId":"Q-1"}}'],
    )
    result = harness.runner.run_review(
        review_context(make_dispatch(), tmp_path / "ws", artifact=comment.digest)
    )
    assert result == ReviewResult(clarification=ClarificationRequest("Which scope?", (), "Q-1"))


def test_implementation_review_prompt_mentions_head_and_scope(tmp_path: Path) -> None:
    """Implementation review instructions bind the exact head SHA and scope."""
    harness = Harness(tmp_path / "ws", responses=['{"verdict":"implementation-go"}'])
    dispatch = make_dispatch(role="implementation", artifact=_HEAD)
    result = harness.runner.run_review(review_context(dispatch, tmp_path / "ws", artifact=_HEAD))
    assert result.verdict == "implementation-go"
    prompt = harness.prompts[0]["prompt"]
    assert isinstance(prompt, str)
    assert _HEAD in prompt
    assert "implementation" in prompt


def test_drive_green_returns_existing_merge_commit_without_agent(tmp_path: Path) -> None:
    """An already merged pull request yields its verified merge commit."""
    harness = Harness(tmp_path / "ws", prs=[make_pr(state="MERGED", merge_commit=_HEAD)])
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD, state="state:implementation-go")
    result = harness.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    assert result.merged_sha == _HEAD
    assert result.changed_paths == ("src/app.py",)
    assert result.human_approved is True
    assert result.pr_number == 7
    assert harness.prompts == []


def test_drive_green_rejects_unverifiable_existing_merge(tmp_path: Path) -> None:
    """A merged pull request without a valid merge commit fails closed."""
    harness = Harness(tmp_path / "ws", prs=[make_pr(state="MERGED", merge_commit=None)])
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    with pytest.raises(FactoryRunnerError, match="invalid_merge_receipt"):
        harness.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))


def test_drive_green_requires_found_pr_and_matching_head(tmp_path: Path) -> None:
    """Drive-green fails when the PR is missing or moved past the approved head."""
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    missing = Harness(tmp_path / "ws", pr_number=None)
    with pytest.raises(FactoryRunnerError, match="pull_request_not_found"):
        missing.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    moved = Harness(tmp_path / "ws", prs=[make_pr(head=_OTHER_HEAD)])
    with pytest.raises(FactoryRunnerError, match="pull_request_head_mismatch"):
        moved.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))


@pytest.mark.parametrize(
    ("files", "protected", "task", "submodules", "reason"),
    [
        (("docs/adr/028-new.md",), (), {}, "", "protected_path"),
        ((".github/workflows/ci.yml",), (), {}, "", "protected_path"),
        (("configs/nats/server.conf",), (), {}, "", "protected_path"),
        ((".gitmodules",), (), {}, "", "protected_path"),
        (("secrets/token.txt",), (), {}, "", "secret_path"),
        (("infra/main.tf",), ("infra/",), {}, "", "protected_path"),
        (("src/app.py",), (), {"mergePolicy": {"modelEscalated": True}}, "", "model_escalated"),
        (
            ("shared/Hephaestus/x.py",),
            (),
            {},
            '[submodule "x"]\n\tpath = shared/Hephaestus\n',
            "submodule_change",
        ),
    ],
)
def test_drive_green_high_risk_paths_pause_for_human_merge(
    tmp_path: Path,
    files: tuple[str, ...],
    protected: tuple[str, ...],
    task: dict[str, object],
    submodules: str,
    reason: str,
) -> None:
    """Deterministic high-risk changes ask a clarification instead of merging."""
    workspace = tmp_path / "ws"
    harness = Harness(
        workspace,
        files=files,
        protected_paths=protected,
        prs=[make_pr()],
    )
    if submodules:
        (workspace / ".gitmodules").write_text(submodules, encoding="utf-8")
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    context = DriveGreenContext(
        dispatch=dispatch,
        task=task,
        workspace=workspace,
        session_id="s",
        reviewer_id="reviewer",
        artifact=_HEAD,
    )
    result = harness.runner.run_drive_green(context)
    assert result.clarification is not None
    assert reason in result.clarification.question
    assert result.clarification.question_id == "Q-merge-task-1-g2"
    assert result.clarification.options == ("Merge manually and confirm", "Cancel")
    assert harness.prompts == []


def test_drive_green_autonomous_merge_verifies_merge_commit(tmp_path: Path) -> None:
    """A low-risk PR merges through a fresh agent turn and reads back the merge SHA."""
    harness = Harness(
        tmp_path / "ws",
        responses=[f'{{"mergedSha":"{_HEAD}"}}'],
        prs=[make_pr(), make_pr(state="MERGED", merge_commit=_HEAD)],
        files=("src/app.py", "tests/test_app.py"),
    )
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD, state="state:implementation-go")
    result = harness.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    assert result.merged_sha == _HEAD
    assert result.changed_paths == ("src/app.py", "tests/test_app.py")
    assert result.human_approved is False
    assert result.pr_number == 7
    assert harness.prompts[0]["tool_scope"] == "Read,Glob,Grep,Bash"
    prompt = harness.prompts[0]["prompt"]
    assert isinstance(prompt, str)
    assert "pull_request" in prompt
    assert _PR_URL in prompt


def test_drive_green_rejects_unverified_or_mismatched_merge(tmp_path: Path) -> None:
    """Reported merge SHAs must match the pull request readback and state."""
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    not_merged = Harness(
        tmp_path / "ws",
        responses=[f'{{"mergedSha":"{_HEAD}"}}'],
        prs=[make_pr(), make_pr(state="OPEN")],
    )
    with pytest.raises(FactoryRunnerError, match="merge_not_verified"):
        not_merged.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    mismatch = Harness(
        tmp_path / "ws",
        responses=[f'{{"mergedSha":"{_HEAD}"}}'],
        prs=[make_pr(), make_pr(state="MERGED", merge_commit=_OTHER_HEAD)],
    )
    with pytest.raises(FactoryRunnerError, match="merge_sha_mismatch"):
        mismatch.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))


def test_drive_green_rejects_invalid_agent_results(tmp_path: Path) -> None:
    """Drive-green rejects malformed merge receipts, findings, and extra fields."""
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    for response, code in [
        ('{"mergedSha":"not-a-sha"}', "invalid_merge_receipt"),
        ('{"mergedSha":"' + _HEAD + '","extra":1}', "invalid_agent_result"),
        ('{"scope":"plan"}', "missing_findings"),
    ]:
        harness = Harness(tmp_path / "ws", responses=[response])
        with pytest.raises(FactoryRunnerError, match=code):
            harness.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))


def test_drive_green_findings_post_comment_or_use_reference(tmp_path: Path) -> None:
    """Drive-green validation failures return posted or referenced findings."""
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    posted = Harness(
        tmp_path / "ws",
        responses=['{"findings":{"check":"red"},"scope":"plan"}'],
    )
    result = posted.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    assert result.findings_ref == "https://github.com/owner/name/issues/42#c1"
    assert result.findings == {"check": "red"}
    assert result.scope == "plan"
    assert "implementation-no-go" in posted.posted[0]

    referenced = Harness(
        tmp_path / "ws",
        responses=[f'{{"findingsRef":"{_URL}","scope":"requirements"}}'],
    )
    result = referenced.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    assert result.findings_ref == _URL
    assert result.scope == "requirements"
    assert referenced.posted == []


def test_drive_green_clarification_returns_request(tmp_path: Path) -> None:
    """A drive-green clarification is passed through."""
    harness = Harness(
        tmp_path / "ws",
        responses=['{"clarification":{"question":"Needs manual merge"}}'],
    )
    dispatch = make_dispatch(role="drive-green", artifact=_HEAD)
    result = harness.runner.run_drive_green(drive_context(dispatch, tmp_path / "ws"))
    assert result.clarification == ClarificationRequest("Needs manual merge")


def test_private_model_escalation_and_submodule_parser(tmp_path: Path) -> None:
    """Merge policy reads only explicit task escalation and valid submodule paths."""
    assert factory_runner._model_escalated({}) is False
    assert factory_runner._model_escalated({"mergePolicy": "bad"}) is False
    assert factory_runner._model_escalated({"mergePolicy": {"modelEscalated": True}}) is True
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert factory_runner._submodule_paths(workspace) == ()
    (workspace / ".gitmodules").write_text(
        '[submodule "a"]\n\tpath = libs/a\n\turl = x\nbadline\npath = /abs\npath = ../rel\n'
        "path = libs/b\n",
        encoding="utf-8",
    )
    assert factory_runner._submodule_paths(workspace) == ("libs/a", "libs/b")


def test_default_execute_dispatches_claude_and_other_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default executor uses fresh Claude sessions and the shared runtime."""
    calls: list[dict[str, object]] = []

    def fake_claude(**kwargs: object) -> tuple[str, str]:
        calls.append(kwargs)
        return '{"status":"completed"}', "session"

    monkeypatch.setattr(factory_runner, "invoke_claude_with_session", fake_claude)
    output = factory_runner._default_execute(
        agent="claude",
        prompt="p",
        cwd=tmp_path,
        timeout=10,
        model="m",
        session_key="k",
        tool_scope="Read",
    )
    assert output == '{"status":"completed"}'
    assert calls[0]["session_lifecycle"] == "start-new"
    assert calls[0]["require_new_session"] is True
    assert calls[0]["permission_mode"] == "dontAsk"
    assert calls[0]["input_via_stdin"] is True
    assert calls[0]["allowed_tools"] == "Read"

    monkeypatch.setattr(
        factory_runner,
        "run_agent_text",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout='{"ok":true}'),
    )
    assert (
        factory_runner._default_execute(
            agent="codex",
            prompt="p",
            cwd=tmp_path,
            timeout=10,
            model="m",
            session_key="k",
            tool_scope="Read",
        )
        == '{"ok":true}'
    )
    monkeypatch.setattr(
        factory_runner,
        "run_agent_text",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    with pytest.raises(FactoryRunnerError, match="agent_failed"):
        factory_runner._default_execute(
            agent="codex",
            prompt="p",
            cwd=tmp_path,
            timeout=10,
            model="m",
            session_key="k",
            tool_scope="Read",
        )


def test_default_issue_reader_and_comment_poster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default GitHub seams parse issue JSON and post through body files."""
    payload = {
        "title": "Title",
        "body": "Body",
        "comments": [{"url": _URL, "body": "Comment"}],
    }
    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(payload)),
    )
    issue = factory_runner._default_read_issue("owner/name", 42)
    assert issue.title == "Title"
    assert issue.comments[0].digest == digest("Comment")

    for stdout in ["not json", "[]", '{"title": 1, "body": "", "comments": []}']:
        monkeypatch.setattr(
            factory_runner,
            "_gh_call",
            lambda *args, _stdout=stdout, **kwargs: SimpleNamespace(stdout=_stdout),
        )
        with pytest.raises(FactoryRunnerError, match="invalid_issue_response"):
            factory_runner._default_read_issue("owner/name", 42)

    monkeypatch.setattr(
        factory_runner, "_gh_call", lambda *args, **kwargs: SimpleNamespace(stdout=_URL)
    )
    assert factory_runner._default_post_comment("owner/name", 42, "body") == _URL
    with pytest.raises(FactoryRunnerError, match="invalid_comment_body"):
        factory_runner._default_post_comment("owner/name", 42, "")
    with pytest.raises(FactoryRunnerError, match="invalid_comment_response"):
        monkeypatch.setattr(
            factory_runner, "_gh_call", lambda *args, **kwargs: SimpleNamespace(stdout="bad")
        )
        factory_runner._default_post_comment("owner/name", 42, "body")


def test_default_pull_request_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default pull request seams parse snapshots, files, and head lookups."""
    payload = {
        "number": 7,
        "url": _PR_URL,
        "headRefOid": _HEAD,
        "headRefName": "feature",
        "state": "MERGED",
        "mergeCommit": {"oid": _HEAD},
    }
    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(payload)),
    )
    snapshot = factory_runner._default_read_pr("owner/name", 7)
    assert snapshot.merge_commit == _HEAD
    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=json.dumps({**payload, "mergeCommit": None})
        ),
    )
    assert factory_runner._default_read_pr("owner/name", 7).merge_commit is None

    files_payload = {"files": [{"path": "a.py"}, {"path": "b.py"}]}
    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(files_payload)),
    )
    assert factory_runner._default_read_pr_files("owner/name", 7) == ("a.py", "b.py")

    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=json.dumps(
                [
                    {"number": 3, "state": "closed"},
                    {"number": 9, "state": "open"},
                    {"number": 11, "state": "merged"},
                ]
            )
        ),
    )
    assert factory_runner._default_find_pr("owner/name", _HEAD) == 9
    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(stdout="[]"),
    )
    assert factory_runner._default_find_pr("owner/name", _HEAD) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {
            "number": 0,
            "url": _PR_URL,
            "headRefOid": _HEAD,
            "headRefName": "f",
            "state": "OPEN",
            "mergeCommit": None,
        },
        {
            "number": 7,
            "url": "bad",
            "headRefOid": _HEAD,
            "headRefName": "f",
            "state": "OPEN",
            "mergeCommit": None,
        },
        {
            "number": 7,
            "url": _PR_URL,
            "headRefOid": "bad",
            "headRefName": "f",
            "state": "OPEN",
            "mergeCommit": None,
        },
        {
            "number": 7,
            "url": _PR_URL,
            "headRefOid": _HEAD,
            "headRefName": 1,
            "state": "OPEN",
            "mergeCommit": None,
        },
        {
            "number": 7,
            "url": _PR_URL,
            "headRefOid": _HEAD,
            "headRefName": "f",
            "state": "UNKNOWN",
            "mergeCommit": None,
        },
        {
            "number": 7,
            "url": _PR_URL,
            "headRefOid": _HEAD,
            "headRefName": "f",
            "state": "OPEN",
            "mergeCommit": [],
        },
    ],
)
def test_pull_request_snapshot_rejects_invalid_payloads(payload: dict[str, object]) -> None:
    """Malformed pull request payloads fail closed."""
    with pytest.raises(FactoryRunnerError, match="invalid_pull_request_response"):
        factory_runner._pr_snapshot(payload)


def test_default_issue_comment_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Malformed or oversized issue comments fail closed."""
    for body, code in [
        ("x" * (70 * 1024), "issue_comment_too_large"),
    ]:
        payload = {"title": "T", "body": "B", "comments": [{"url": _URL, "body": body}]}
        monkeypatch.setattr(
            factory_runner,
            "_gh_call",
            lambda *args, _payload=payload, **kwargs: SimpleNamespace(stdout=json.dumps(_payload)),
        )
        with pytest.raises(FactoryRunnerError, match=code):
            factory_runner._default_read_issue("owner/name", 42)
    payload = {"title": "T", "body": "B", "comments": [{"body": "x"}]}
    monkeypatch.setattr(
        factory_runner,
        "_gh_call",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(payload)),
    )
    with pytest.raises(FactoryRunnerError, match="invalid_issue_response"):
        factory_runner._default_read_issue("owner/name", 42)


def test_default_prepare_workspace_clones_and_checks_out_pr_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace preparation clones an empty directory and fetches the PR branch."""
    workspace = tmp_path / "ws"
    calls: list[tuple[list[str], dict[str, object]]] = []
    gh_calls: list[list[str]] = []

    def fake_gh(args: list[str], **kwargs: object) -> SimpleNamespace:
        gh_calls.append(args)
        if args[:2] == ["pr", "view"]:
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "number": 7,
                        "url": _PR_URL,
                        "headRefOid": _HEAD,
                        "headRefName": "feature",
                        "state": "OPEN",
                        "mergeCommit": None,
                    }
                )
            )
        if args[:2] == ["api", "repos/owner/name/commits/" + _HEAD + "/pulls"]:
            return SimpleNamespace(stdout=json.dumps([{"number": 7, "state": "open"}]))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(factory_runner, "_gh_call", fake_gh)
    monkeypatch.setattr(factory_runner, "build_remote_git_env", lambda: {"GIT": "1"})

    def fake_run_git(args: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((args, kwargs))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(factory_runner, "run_git", fake_run_git)
    dispatch = make_dispatch(role="implementation", artifact=_HEAD)
    factory_runner._default_prepare_workspace(dispatch, workspace)
    assert gh_calls[0] == ["repo", "clone", "owner/name", str(workspace)]
    assert calls[0][0] == ["fetch", "origin", "feature"]
    assert calls[1][0] == ["checkout", "-B", "feature", "FETCH_HEAD"]
    assert calls[0][1]["env"] == {"GIT": "1"}

    non_empty = tmp_path / "busy"
    non_empty.mkdir()
    (non_empty / "file").write_text("x", encoding="utf-8")
    with pytest.raises(FactoryRunnerError, match="workspace_not_empty"):
        factory_runner._default_prepare_workspace(dispatch, non_empty)


def test_clarification_parser_rejects_malformed_requests() -> None:
    """Agent clarification objects enforce exact shape and bounds."""
    cases: list[dict[str, object]] = [
        {"clarification": []},
        {"clarification": {"question": "q", "extra": 1}},
        {"clarification": {"question": ""}},
        {"clarification": {"question": "q" * 4097}},
        {"clarification": {"question": "q", "options": "a"}},
        {"clarification": {"question": "q", "options": ["a"] * 17}},
        {"clarification": {"question": "q", "options": [1]}},
        {"clarification": {"question": "q", "questionId": 3}},
        {"status": "completed", "clarification": {"question": "q"}},
    ]
    for raw in cases:
        with pytest.raises(FactoryRunnerError):
            factory_runner._clarification_from(raw)
    assert factory_runner._clarification_from({"status": "completed"}) is None


def test_findings_render_is_bounded() -> None:
    """Rendered findings comments stay within the GitHub comment bound."""
    body = factory_runner._render_findings("implementation-no-go", _HEAD, {"summary": "red"})
    assert "implementation-no-go" in body
    assert _HEAD in body
    with pytest.raises(FactoryRunnerError, match="findings_too_large"):
        factory_runner._render_findings("implementation-no-go", _HEAD, {"blob": "x" * (70 * 1024)})
    with pytest.raises(FactoryRunnerError, match="findings_too_large"):
        factory_runner._render_findings("implementation-no-go", _HEAD, {"v": float("nan")})


def test_context_fencing_rejects_oversized_context(tmp_path: Path) -> None:
    """Oversized issue text fails before the agent turn starts."""
    harness = Harness(tmp_path / "ws", issue=make_issue(body="x" * (140 * 1024)))
    with pytest.raises(FactoryRunnerError, match="context_too_large"):
        harness.runner.run_stage(stage_context(make_dispatch(), tmp_path / "ws"))
    assert harness.prompts == []
