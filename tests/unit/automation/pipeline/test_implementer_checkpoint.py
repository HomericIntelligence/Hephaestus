"""Unit tests for the implementer checkpoint module (issue #3435).

Git and clock seams use test doubles except for the real-Git regression cases.
Worktrees live under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hephaestus.automation.agent_config import AGENT_IMPLEMENTER
from hephaestus.automation.pipeline import implementer_checkpoint
from hephaestus.automation.pipeline.git_jobs import IMPLEMENTATION_INSPECTION_DIFF_MAX_BYTES
from hephaestus.automation.pipeline.implementer_checkpoint import (
    ImplementerCheckpoint,
    LaneSnapshot,
    apply_timeout_session_continuity,
    checkpoint_path,
    classify_agent_completion,
    collect_lane,
    discard_checkpoint,
    interval_from_config,
    lane_identity,
    observe_in_flight,
    read_checkpoint,
    resume_context_for,
    stamp_turn,
    validate_checkpoint,
    write_checkpoint,
)
from hephaestus.automation.pipeline.jobs import AgentJob, JobHandle, JobResult
from hephaestus.automation.pipeline.routing import StageName
from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
from hephaestus.constants import IMPLEMENTER_CHECKPOINT_INTERVAL_S
from hephaestus.git.snapshot import (
    _BoundedGitOutput,
    _GitInspectionResourceLimitError,
    _run_bounded_git_output,
)
from hephaestus.io.utils import write_secure

HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def _bounded_diff(text: str = "") -> _BoundedGitOutput:
    encoded = text.encode()
    return _BoundedGitOutput(
        text=text,
        sha256=hashlib.sha256(encoded).hexdigest(),
        byte_count=len(encoded),
    )


@pytest.fixture(autouse=True)
def _empty_bounded_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep existing Git fakes strict while supplying an empty binary diff."""
    monkeypatch.setattr(
        implementer_checkpoint,
        "_run_bounded_git_output",
        lambda *args, **kwargs: _bounded_diff(),
    )


def _completed(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["git"], 0, stdout, "")


def _fake_run_git(
    *,
    git_dir: Path,
    head: str = HEAD,
    status: str = "",
) -> Any:
    """Return a run_git stand-in answering the checkpoint metadata queries."""

    def _run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        subcommand = args[2:]
        if subcommand == ["rev-parse", "--git-dir"]:
            return _completed(f"{git_dir}\n")
        if subcommand == ["rev-parse", "HEAD"]:
            return _completed(f"{head}\n")
        if subcommand == ["status", "--porcelain=v1"]:
            return _completed(status)
        raise AssertionError(f"unexpected git invocation: {args!r}")

    return _run


def _raising_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    raise AssertionError(f"disabled path must not call git: {args!r}")


def _failing_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    raise subprocess.CalledProcessError(1, args, "", "fatal: not a git repository")


def _real_git(repo: Path, *args: str) -> str:
    """Run Git in a temporary repository and return its standard output."""
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _real_repository(tmp_path: Path) -> Path:
    """Create a repository with one tracked text file."""
    repo = tmp_path / "real-lane"
    repo.mkdir()
    _real_git(repo, "init", "-q", "-b", "main")
    _real_git(repo, "config", "user.email", "test@example.invalid")
    _real_git(repo, "config", "user.name", "Test User")
    (repo / "tracked.txt").write_bytes(b"before\n")
    _real_git(repo, "add", "tracked.txt")
    _real_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial")
    return repo


def _config(**overrides: Any) -> Any:
    return SimpleNamespace(**overrides)


def _lane(tmp_path: Path, *, files: tuple[str, ...] = ("a.py",)) -> LaneSnapshot:
    git_dir = tmp_path / "lane" / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    return LaneSnapshot(git_dir=git_dir, head_sha=HEAD, changed_files=files)


def _write_test_checkpoint(
    lane: LaneSnapshot,
    *,
    issue: int = 1,
    branch: str = "1-auto-impl",
    worktree: str,
    elapsed_s: float = 42.0,
    attempt: int = 1,
    step: str = "turn in progress",
    last_test_result: str = "",
    session_id: str | None = None,
) -> ImplementerCheckpoint:
    return write_checkpoint(
        lane,
        issue=issue,
        branch=branch,
        worktree=worktree,
        elapsed_s=elapsed_s,
        attempt=attempt,
        step=step,
        last_test_result=last_test_result,
        session_id=session_id,
    )


def _make_item(
    *,
    issue: int | None = 1,
    stage: StageName = StageName.IMPLEMENTATION,
    worktree: str = "",
    branch: str = "1-auto-impl",
    stamp: float | None = None,
) -> WorkItem:
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=issue,
        pr=None,
        stage=stage,
        state="IMPLEMENT_WAIT",
    )
    item.branch = branch
    item.worktree = worktree
    if stamp is not None:
        stamp_turn(item, now=stamp)
    return item


def _make_handle(tmp_path: Path, *, session_agent: str = AGENT_IMPLEMENTER) -> JobHandle:
    job = AgentJob(
        repo="test-repo",
        issue=1,
        agent="claude",
        model="model",
        prompt_builder=lambda: "",
        cwd=tmp_path,
        timeout_s=60,
        session_agent=session_agent,
        descr="implement",
    )
    return JobHandle(job=job, on_done_state="TEST_WAIT")


class TestIntervalFromConfig:
    """Config-read behavior of the interval accessor."""

    def test_default_when_unset(self) -> None:
        """The shipped default disables periodic writes, not dispatch or timeout salvage."""
        assert IMPLEMENTER_CHECKPOINT_INTERVAL_S == 0
        assert interval_from_config(_config()) == 0

    def test_zero_is_accepted(self) -> None:
        assert interval_from_config(_config(implementer_checkpoint_interval=0)) == 0

    def test_positive_value(self) -> None:
        assert interval_from_config(_config(implementer_checkpoint_interval=60)) == 60

    def test_negative_fails(self) -> None:
        with pytest.raises(ValueError, match="must be nonnegative"):
            interval_from_config(_config(implementer_checkpoint_interval=-1))


class TestCheckpointRoundTrip:
    """Write, read, validate, and discard one checkpoint record."""

    def test_write_read_validate(self, tmp_path: Path) -> None:
        lane = _lane(tmp_path)
        worktree = str(tmp_path / "lane")
        checkpoint = _write_test_checkpoint(lane, worktree=worktree, last_test_result="17 passed")
        path = checkpoint_path(lane.git_dir)
        assert path.exists()

        raw = read_checkpoint(path)
        assert raw is not None
        restored = validate_checkpoint(raw, issue=1, branch="1-auto-impl", worktree=worktree)
        assert restored is not None
        assert restored == checkpoint
        assert restored.elapsed_s == 42.0
        assert restored.changed_files == ("a.py",)
        assert restored.last_test_result == "17 passed"

    def test_read_checkpoint_missing_or_undecodable(self, tmp_path: Path) -> None:
        missing = tmp_path / "lane" / ".git" / "checkpoint.json"
        assert read_checkpoint(missing) is None
        missing.parent.mkdir(parents=True)
        missing.write_text("not json", encoding="utf-8")
        assert read_checkpoint(missing) is None
        missing.write_text(json.dumps(["a", "list"]), encoding="utf-8")
        assert read_checkpoint(missing) is None

    def test_write_bounds_long_fields(self, tmp_path: Path) -> None:
        files = (*tuple(f"src/file{i}.py" for i in range(60)), "x" * 500)
        lane = _lane(tmp_path, files=files)
        checkpoint = _write_test_checkpoint(
            lane,
            worktree=str(tmp_path / "lane"),
            step="y" * 500,
            last_test_result="z" * 1000,
            session_id="s" * 500,
        )
        assert len(checkpoint.changed_files) == 50
        assert all(len(path) <= 200 for path in checkpoint.changed_files)
        assert len(checkpoint.last_step) == 200
        assert len(checkpoint.last_test_result) == 500
        assert checkpoint.session_id is not None
        assert len(checkpoint.session_id) == 128

    def test_lane_identity_binds_branch_and_path(self) -> None:
        assert lane_identity("1-auto-impl", "/wt") == "1-auto-impl@/wt"

    def test_validate_rejects_mismatches(self, tmp_path: Path) -> None:
        lane = _lane(tmp_path)
        worktree = str(tmp_path / "lane")
        _write_test_checkpoint(lane, worktree=worktree)
        raw = read_checkpoint(checkpoint_path(lane.git_dir))
        assert raw is not None

        assert validate_checkpoint(raw, issue=2, branch="1-auto-impl", worktree=worktree) is None
        assert validate_checkpoint(raw, issue=1, branch="other", worktree=worktree) is None
        assert validate_checkpoint(raw, issue=1, branch="1-auto-impl", worktree="/other") is None

        for field, bad in (
            ("schema_version", 99),
            ("elapsed_s", -1.0),
            ("elapsed_s", float("nan")),
            ("attempt", 0),
            ("head_sha", "not-a-sha"),
        ):
            broken = dict(raw)
            broken[field] = bad
            restored = validate_checkpoint(broken, issue=1, branch="1-auto-impl", worktree=worktree)
            assert restored is None, f"{field}={bad!r} must not validate"

    def test_discard_best_effort(self, tmp_path: Path) -> None:
        lane = _lane(tmp_path)
        path = checkpoint_path(lane.git_dir)
        discard_checkpoint(path)  # missing file is not an error
        _write_test_checkpoint(lane, worktree=str(tmp_path / "lane"))
        assert path.exists()
        discard_checkpoint(path)
        assert not path.exists()

    def _patched_lane(
        self, tmp_path: Path, text: str = "diff --git a/a.py b/a.py\n+change\n"
    ) -> LaneSnapshot:
        return LaneSnapshot(
            git_dir=_lane(tmp_path).git_dir,
            head_sha=HEAD,
            changed_files=("a.py", "notes.txt"),
            untracked_files=("notes.txt",),
            patch=_bounded_diff(text),
        )

    def test_patch_sidecar_is_bounded_referenced_and_owner_only(self, tmp_path: Path) -> None:
        lane = self._patched_lane(tmp_path)
        checkpoint = _write_test_checkpoint(lane, worktree=str(tmp_path / "lane"))
        path = checkpoint_path(lane.git_dir)

        assert checkpoint.patch_filename is not None
        patch = lane.patch
        assert patch is not None
        sidecar = lane.git_dir / checkpoint.patch_filename
        assert sidecar.read_text(encoding="utf-8") == patch.text
        assert sidecar.stat().st_mode & 0o777 == 0o600
        assert checkpoint.patch_byte_count == patch.byte_count
        assert checkpoint.patch_sha256 == patch.sha256
        assert checkpoint.untracked_files == ("notes.txt",)
        raw_text = path.read_text(encoding="utf-8")
        assert "BINARY-PATCH" not in raw_text
        assert patch.text not in raw_text

    def test_successful_capture_removes_previous_sidecar(self, tmp_path: Path) -> None:
        first_lane = self._patched_lane(tmp_path, "first patch\n")
        first = _write_test_checkpoint(first_lane, worktree=str(tmp_path / "lane"))
        assert first.patch_filename is not None
        first_path = first_lane.git_dir / first.patch_filename
        orphan = first_lane.git_dir / (
            f"{implementer_checkpoint.CHECKPOINT_PATCH_PREFIX}{'0' * 32}.patch"
        )
        orphan.write_text("orphan", encoding="utf-8")
        foreign = first_lane.git_dir / "foreign.patch"
        foreign.write_text("keep", encoding="utf-8")

        second = _write_test_checkpoint(
            self._patched_lane(tmp_path, "second patch\n"), worktree=str(tmp_path / "lane")
        )

        assert second.patch_filename is not None
        assert second.patch_filename != first.patch_filename
        assert not first_path.exists()
        assert not orphan.exists()
        assert foreign.read_text(encoding="utf-8") == "keep"
        assert (second_lane := second.patch_filename) is not None
        assert (first_lane.git_dir / second_lane).read_text(encoding="utf-8") == "second patch\n"

    def test_failed_json_commit_preserves_previous_generation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first_lane = self._patched_lane(tmp_path, "first patch\n")
        first = _write_test_checkpoint(first_lane, worktree=str(tmp_path / "lane"))
        path = checkpoint_path(first_lane.git_dir)
        before = path.read_bytes()
        assert first.patch_filename is not None
        first_sidecar = first_lane.git_dir / first.patch_filename
        real_write_secure = write_secure

        def fail_json(filepath: Path, content: str, **kwargs: Any) -> None:
            if filepath == path:
                raise OSError("injected JSON failure")
            real_write_secure(filepath, content, **kwargs)

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.implementer_checkpoint.write_secure", fail_json
        )
        with pytest.raises(OSError, match="injected JSON failure"):
            _write_test_checkpoint(
                self._patched_lane(tmp_path, "second patch\n"),
                worktree=str(tmp_path / "lane"),
            )

        assert path.read_bytes() == before
        assert first_sidecar.read_text(encoding="utf-8") == "first patch\n"
        assert list(first_lane.git_dir.glob("hephaestus-implementer-checkpoint-*.patch")) == [
            first_sidecar
        ]

    def test_transient_checkpoint_read_failure_preserves_previous_generation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first_lane = self._patched_lane(tmp_path, "first patch\n")
        first = _write_test_checkpoint(first_lane, worktree=str(tmp_path / "lane"))
        path = checkpoint_path(first_lane.git_dir)
        before = path.read_bytes()
        assert first.patch_filename is not None
        first_sidecar = first_lane.git_dir / first.patch_filename
        sidecar_before = first_sidecar.read_bytes()
        real_read_text = Path.read_text

        def fail_checkpoint_read(filepath: Path, *args: Any, **kwargs: Any) -> str:
            if filepath == path:
                raise OSError("injected checkpoint read failure")
            return real_read_text(filepath, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fail_checkpoint_read)
        failed_capture = LaneSnapshot(
            git_dir=first_lane.git_dir,
            head_sha=HEAD,
            changed_files=("a.py",),
            patch_capture_failed=True,
        )
        with pytest.raises(OSError, match="injected checkpoint read failure"):
            _write_test_checkpoint(failed_capture, worktree=str(tmp_path / "lane"))

        assert path.read_bytes() == before
        assert first_sidecar.read_bytes() == sidecar_before
        assert list(first_lane.git_dir.glob("hephaestus-implementer-checkpoint-*.patch")) == [
            first_sidecar
        ]

    def test_oversized_diff_preserves_previous_generation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first_lane = self._patched_lane(tmp_path, "first patch\n")
        first = _write_test_checkpoint(first_lane, worktree=str(tmp_path / "lane"))
        path = checkpoint_path(first_lane.git_dir)
        before = path.read_bytes()
        monkeypatch.setattr(
            implementer_checkpoint,
            "run_git",
            _fake_run_git(git_dir=first_lane.git_dir, status=" M a.py\n"),
        )

        def oversized(*args: Any, **kwargs: Any) -> _BoundedGitOutput:
            raise _GitInspectionResourceLimitError("too large")

        monkeypatch.setattr(implementer_checkpoint, "_run_bounded_git_output", oversized)
        lane = collect_lane(tmp_path / "lane", timeout_s=10)
        retained = _write_test_checkpoint(lane, worktree=str(tmp_path / "lane"))

        assert retained == first
        assert path.read_bytes() == before
        assert first.patch_filename is not None
        assert (first_lane.git_dir / first.patch_filename).read_text(encoding="utf-8") == (
            "first patch\n"
        )

    def test_failed_sidecar_write_without_previous_generation_writes_patch_free_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lane = self._patched_lane(tmp_path)
        real_write_secure = write_secure

        def fail_patch(filepath: Path, content: str, **kwargs: Any) -> None:
            if filepath.suffix == ".patch":
                raise OSError("injected sidecar failure")
            real_write_secure(filepath, content, **kwargs)

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.implementer_checkpoint.write_secure", fail_patch
        )
        checkpoint = _write_test_checkpoint(lane, worktree=str(tmp_path / "lane"))

        assert checkpoint.patch_filename is None
        assert checkpoint.untracked_files == ("notes.txt",)
        assert checkpoint_path(lane.git_dir).exists()
        assert list(lane.git_dir.glob("hephaestus-implementer-checkpoint-*.patch")) == []

    def test_discard_removes_checkpoint_and_module_sidecars(self, tmp_path: Path) -> None:
        lane = self._patched_lane(tmp_path)
        checkpoint = _write_test_checkpoint(lane, worktree=str(tmp_path / "lane"))
        assert checkpoint.patch_filename is not None
        sidecar = lane.git_dir / checkpoint.patch_filename
        orphan = lane.git_dir / (
            f"{implementer_checkpoint.CHECKPOINT_PATCH_PREFIX}{'1' * 32}.patch"
        )
        orphan.write_text("orphan", encoding="utf-8")
        foreign = lane.git_dir / "unrelated.patch"
        foreign.write_text("keep", encoding="utf-8")

        discard_checkpoint(checkpoint_path(lane.git_dir))

        assert not checkpoint_path(lane.git_dir).exists()
        assert not sidecar.exists()
        assert not orphan.exists()
        assert foreign.read_text(encoding="utf-8") == "keep"

    def test_failed_checkpoint_unlink_preserves_sidecars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lane = self._patched_lane(tmp_path)
        checkpoint = _write_test_checkpoint(lane, worktree=str(tmp_path / "lane"))
        assert checkpoint.patch_filename is not None
        assert lane.patch is not None
        sidecar = lane.git_dir / checkpoint.patch_filename
        orphan = lane.git_dir / (
            f"{implementer_checkpoint.CHECKPOINT_PATCH_PREFIX}{'1' * 32}.patch"
        )
        orphan.write_text("orphan", encoding="utf-8")
        path = checkpoint_path(lane.git_dir)
        real_unlink = Path.unlink

        def fail_checkpoint_unlink(filepath: Path, *args: Any, **kwargs: Any) -> None:
            if filepath == path:
                raise OSError("injected checkpoint unlink failure")
            real_unlink(filepath, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_checkpoint_unlink)
        discard_checkpoint(path)

        assert path.exists()
        assert sidecar.read_text(encoding="utf-8") == lane.patch.text
        assert orphan.read_text(encoding="utf-8") == "orphan"


class TestCollectLane:
    """Lane snapshot collection through the faked Git seam."""

    def test_collect_parses_porcelain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        status = " M a.py\n?? b.py\nR  old.py -> new.py\n"
        monkeypatch.setattr(
            implementer_checkpoint,
            "run_git",
            _fake_run_git(git_dir=tmp_path / "lane" / ".git", status=status),
        )
        lane = collect_lane(tmp_path / "lane", timeout_s=10)
        assert lane.head_sha == HEAD
        assert lane.changed_files == ("a.py", "b.py", "new.py")
        assert lane.untracked_files == ("b.py",)

    def test_collect_captures_staged_unstaged_binary_diff_and_untracked_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        status = "M  staged.py\n M unstaged.py\n?? notes.txt\n?? assets/data.bin\n"
        monkeypatch.setattr(
            implementer_checkpoint,
            "run_git",
            _fake_run_git(git_dir=tmp_path / "lane" / ".git", status=status),
        )
        calls: list[dict[str, Any]] = []

        def fake_diff(argv: tuple[str, ...], **kwargs: Any) -> _BoundedGitOutput:
            calls.append({"argv": argv, **kwargs})
            return _bounded_diff("diff --git a/staged.py b/staged.py\nBINARY-PATCH\n")

        monkeypatch.setattr(implementer_checkpoint, "_run_bounded_git_output", fake_diff)
        lane = collect_lane(tmp_path / "lane", timeout_s=10)

        assert calls == [
            {
                "argv": ("git", "diff", "--binary", "--no-ext-diff", "HEAD", "--"),
                "cwd": tmp_path / "lane",
                "timeout": 10,
                "max_bytes": IMPLEMENTATION_INSPECTION_DIFF_MAX_BYTES,
                "retain_text": True,
            }
        ]
        assert lane.patch is not None
        assert "BINARY-PATCH" in lane.patch.text
        assert lane.untracked_files == ("notes.txt", "assets/data.bin")

    def test_real_git_captures_tracked_text_diff(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _real_repository(tmp_path)
        (repo / "tracked.txt").write_text("after\n", encoding="utf-8")
        monkeypatch.setattr(
            implementer_checkpoint, "_run_bounded_git_output", _run_bounded_git_output
        )

        lane = collect_lane(repo, timeout_s=10)

        assert not lane.patch_capture_failed
        assert lane.changed_files == ("tracked.txt",)
        assert lane.patch is not None
        assert "+after" in lane.patch.text

    def test_real_git_preserves_non_utf8_diff_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _real_repository(tmp_path)
        (repo / "tracked.txt").write_bytes(b"after \xff\n")
        monkeypatch.setattr(
            implementer_checkpoint, "_run_bounded_git_output", _run_bounded_git_output
        )
        lane = collect_lane(repo, timeout_s=10)
        assert lane.patch is not None

        checkpoint = _write_test_checkpoint(lane, worktree=str(repo))

        assert checkpoint.patch_filename is not None
        sidecar = lane.git_dir / checkpoint.patch_filename
        expected = lane.patch.text.encode("utf-8", errors="surrogateescape")
        assert b"\xff" in expected
        assert sidecar.read_bytes() == expected
        assert sidecar.stat().st_mode & 0o777 == 0o600
        assert checkpoint.patch_byte_count == len(expected)
        assert checkpoint.patch_sha256 == hashlib.sha256(expected).hexdigest()

    def test_collect_rejects_non_full_sha_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            implementer_checkpoint,
            "run_git",
            _fake_run_git(git_dir=tmp_path / "lane" / ".git", head="short-sha"),
        )
        lane = collect_lane(tmp_path / "lane", timeout_s=10)
        assert lane.head_sha is None

    def test_collect_raises_on_git_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(implementer_checkpoint, "run_git", _failing_run_git)
        with pytest.raises(subprocess.CalledProcessError):
            collect_lane(tmp_path / "lane", timeout_s=10)


class TestResumeContextFor:
    """Fail-closed resume-context selection for the retry prompt."""

    def _prepared(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        head: str = HEAD,
    ) -> Path:
        worktree = tmp_path / "lane"
        git_dir = worktree / ".git"
        git_dir.mkdir(parents=True)
        lane = LaneSnapshot(git_dir=git_dir, head_sha=HEAD, changed_files=("a.py",))
        _write_test_checkpoint(
            lane, worktree=str(worktree), last_test_result="", step="turn in progress"
        )
        monkeypatch.setattr(
            implementer_checkpoint, "run_git", _fake_run_git(git_dir=git_dir, head=head)
        )
        return worktree

    def test_zero_interval_renders_valid_resume_context(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = self._prepared(tmp_path, monkeypatch)
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=0),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert "## Mid-Run Checkpoint From the Previous Turn (Advisory)" in result
        assert "a.py" in result

    def test_missing_checkpoint_returns_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        git_dir = tmp_path / "lane" / ".git"
        git_dir.mkdir(parents=True)
        monkeypatch.setattr(implementer_checkpoint, "run_git", _fake_run_git(git_dir=git_dir))
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=300),
            worktree=tmp_path / "lane",
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert result == ""

    def test_valid_checkpoint_renders_advisory_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = self._prepared(tmp_path, monkeypatch)
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=300),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert "## Mid-Run Checkpoint From the Previous Turn (Advisory)" in result
        assert "a.py" in result
        assert "turn in progress" in result
        assert "advisory only" in result

    def _prepared_patch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, ImplementerCheckpoint]:
        worktree = tmp_path / "lane"
        lane = LaneSnapshot(
            git_dir=worktree / ".git",
            head_sha=HEAD,
            changed_files=("a.py", "notes.txt"),
            untracked_files=("notes.txt",),
            patch=_bounded_diff("diff --git a/a.py b/a.py\nSECRET-PATCH-CONTENT\n"),
        )
        lane.git_dir.mkdir(parents=True)
        checkpoint = _write_test_checkpoint(lane, worktree=str(worktree))
        monkeypatch.setattr(implementer_checkpoint, "run_git", _fake_run_git(git_dir=lane.git_dir))
        return worktree, checkpoint

    def test_valid_patch_metadata_renders_verified_sidecar_location(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree, checkpoint = self._prepared_patch(tmp_path, monkeypatch)
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=0),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert checkpoint.patch_filename is not None
        assert str(worktree / ".git" / checkpoint.patch_filename) in result
        assert str(checkpoint.patch_byte_count) in result
        assert str(checkpoint.patch_sha256) in result
        assert f"`{HEAD}`" in result
        assert "notes.txt" in result
        assert "their contents are not in the patch" in result
        assert "Do not apply the patch blindly" in result
        assert "SECRET-PATCH-CONTENT" not in result

    def test_sidecar_verification_bounds_the_file_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree, checkpoint = self._prepared_patch(tmp_path, monkeypatch)
        assert checkpoint.patch_filename is not None
        sidecar = worktree / ".git" / checkpoint.patch_filename
        real_open = Path.open
        read_sizes: list[int] = []

        class ReadTracker:
            def __init__(self, stream: Any) -> None:
                self.stream = stream

            def __enter__(self) -> ReadTracker:
                self.stream.__enter__()
                return self

            def __exit__(self, *args: Any) -> Any:
                return self.stream.__exit__(*args)

            def read(self, size: int = -1) -> bytes:
                read_sizes.append(size)
                return self.stream.read(size)

        def tracked_open(path: Path, *args: Any, **kwargs: Any) -> Any:
            stream = real_open(path, *args, **kwargs)
            mode = kwargs.get("mode", args[0] if args else "r")
            if path == sidecar and mode == "rb":
                return ReadTracker(stream)
            return stream

        monkeypatch.setattr(Path, "open", tracked_open)
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=0),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )

        assert str(sidecar) in result
        assert read_sizes == [IMPLEMENTATION_INSPECTION_DIFF_MAX_BYTES + 1]

    @pytest.mark.parametrize("damage", ["missing", "tampered", "oversized"])
    def test_missing_or_tampered_sidecar_keeps_legacy_resume_context(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
    ) -> None:
        worktree, checkpoint = self._prepared_patch(tmp_path, monkeypatch)
        assert checkpoint.patch_filename is not None
        sidecar = worktree / ".git" / checkpoint.patch_filename
        if damage == "missing":
            sidecar.unlink()
        elif damage == "oversized":
            sidecar.write_bytes(b"x" * (IMPLEMENTATION_INSPECTION_DIFF_MAX_BYTES + 1))
        else:
            sidecar.write_text("tampered", encoding="utf-8")

        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=0),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )

        assert "## Mid-Run Checkpoint From the Previous Turn (Advisory)" in result
        assert "turn in progress" in result
        assert "a.py" in result
        assert "Patch sidecar:" not in result
        assert "notes.txt" in result

    def test_legacy_schema1_record_ignores_patch_metadata(self, tmp_path: Path) -> None:
        lane = _lane(tmp_path)
        worktree = str(tmp_path / "lane")
        _write_test_checkpoint(lane, worktree=worktree)
        raw = read_checkpoint(checkpoint_path(lane.git_dir))
        assert raw is not None
        legacy = {
            key: value
            for key, value in raw.items()
            if key not in {"patch_filename", "patch_byte_count", "patch_sha256", "untracked_files"}
        }
        additive = {
            **legacy,
            "patch_filename": f"{implementer_checkpoint.CHECKPOINT_PATCH_PREFIX}{'2' * 32}.patch",
            "patch_byte_count": 4,
            "patch_sha256": "0" * 64,
        }
        legacy_checkpoint = validate_checkpoint(
            legacy, issue=1, branch="1-auto-impl", worktree=worktree
        )
        additive_checkpoint = validate_checkpoint(
            additive, issue=1, branch="1-auto-impl", worktree=worktree
        )
        assert legacy_checkpoint is not None
        assert additive_checkpoint is not None
        assert implementer_checkpoint.render_resume_context(
            legacy_checkpoint
        ) == implementer_checkpoint.render_resume_context(additive_checkpoint)

    def test_superseded_head_discards_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = self._prepared(tmp_path, monkeypatch, head=OTHER_HEAD)
        path = checkpoint_path(worktree / ".git")
        assert path.exists()
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=300),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert result == ""
        assert not path.exists()

    def test_malformed_checkpoint_discards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = self._prepared(tmp_path, monkeypatch)
        path = checkpoint_path(worktree / ".git")
        path.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=300),
            worktree=worktree,
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert result == ""
        assert not path.exists()

    def test_git_failure_degrades_to_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(implementer_checkpoint, "run_git", _failing_run_git)
        result = resume_context_for(
            config=_config(implementer_checkpoint_interval=300),
            worktree=tmp_path / "lane",
            issue=1,
            branch="1-auto-impl",
            timeout_s=10,
        )
        assert result == ""


class TestObserveInFlight:
    """Per-tick checkpoint writes, progress events, and tick pruning."""

    def _walk(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        status: str = "",
    ) -> tuple[dict[JobHandle, WorkItem], Path]:
        worktree = tmp_path / "lane"
        git_dir = worktree / ".git"
        git_dir.mkdir(parents=True)
        monkeypatch.setattr(
            implementer_checkpoint, "run_git", _fake_run_git(git_dir=git_dir, status=status)
        )
        item = _make_item(worktree=str(worktree), stamp=100.0)
        return {_make_handle(tmp_path): item}, worktree

    def test_first_write_on_dispatch_no_event(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_flight, worktree = self._walk(tmp_path, monkeypatch, status=" M a.py\n")
        ticks: dict[str, tuple[float, float]] = {}
        events: list[tuple[Any, ...]] = []

        observe_in_flight(
            in_flight,
            ticks=ticks,
            now=110.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: events.append(fields),
        )

        raw = read_checkpoint(checkpoint_path(worktree / ".git"))
        assert raw is not None
        assert raw["last_step"] == "turn dispatched"
        assert raw["elapsed_s"] == pytest.approx(10.0)
        assert raw["changed_files"] == ["a.py"]
        assert events == []
        assert ticks == {"key-1": (100.0, 410.0)}

    def test_interval_write_emits_progress_event(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_flight, worktree = self._walk(tmp_path, monkeypatch)
        ticks: dict[str, tuple[float, float]] = {}
        events: list[tuple[Any, ...]] = []

        observe_in_flight(
            in_flight,
            ticks=ticks,
            now=110.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: events.append(fields),
        )
        # Before the interval has passed: no new write, no event.
        before = checkpoint_path(worktree / ".git").read_text(encoding="utf-8")
        observe_in_flight(
            in_flight,
            ticks=ticks,
            now=200.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: events.append(fields),
        )
        assert checkpoint_path(worktree / ".git").read_text(encoding="utf-8") == before
        assert events == []

        observe_in_flight(
            in_flight,
            ticks=ticks,
            now=420.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: events.append(fields),
        )
        assert len(events) == 1
        event, key, payload = events[0]
        assert event == "implementer_progress"
        assert key == "key-1"
        assert payload["elapsed_s"] == pytest.approx(320.0)
        assert payload["files_touched_count"] == 0
        assert payload["last_step"] == "turn in progress"

    def test_zero_interval_writes_dispatch_without_periodic_write_or_event(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_flight, worktree = self._walk(tmp_path, monkeypatch, status=" M a.py\n")
        events: list[tuple[Any, ...]] = []
        ticks: dict[str, tuple[float, float]] = {}

        def observe(now: float) -> None:
            observe_in_flight(
                in_flight,
                ticks=ticks,
                now=now,
                interval_s=0,
                item_key=lambda item: "key-1",
                metadata_timeout_s=10,
                emit=lambda *fields: events.append(fields),
            )

        observe(110.0)
        path = checkpoint_path(worktree / ".git")
        dispatch = path.read_bytes()
        observe(999.0)

        assert path.read_bytes() == dispatch
        raw = read_checkpoint(path)
        assert raw is not None
        assert raw["last_step"] == "turn dispatched"
        assert events == []
        assert ticks == {"key-1": (100.0, math.inf)}

    def test_tick_entries_pruned_when_item_leaves(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_flight, _worktree = self._walk(tmp_path, monkeypatch)
        ticks: dict[str, tuple[float, float]] = {}
        observe_in_flight(
            in_flight,
            ticks=ticks,
            now=110.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: None,
        )
        assert "key-1" in ticks

        observe_in_flight(
            {},
            ticks=ticks,
            now=120.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: None,
        )
        assert ticks == {}

    def test_non_implementer_items_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(implementer_checkpoint, "run_git", _raising_run_git)
        unstamped = _make_item(worktree=str(tmp_path / "lane"))
        other_stage = _make_item(
            stage=StageName.PLANNING, worktree=str(tmp_path / "lane"), stamp=100.0
        )
        reviewer_job = _make_handle(tmp_path, session_agent="reviewer")
        reviewer_item = _make_item(worktree=str(tmp_path / "lane"), stamp=100.0)
        no_issue_stamped = _make_item(issue=None, worktree=str(tmp_path / "lane"), stamp=100.0)

        ticks: dict[str, tuple[float, float]] = {}
        observe_in_flight(
            {
                _make_handle(tmp_path): unstamped,
                _make_handle(tmp_path): other_stage,
                reviewer_job: reviewer_item,
                _make_handle(tmp_path): no_issue_stamped,
            },
            ticks=ticks,
            now=110.0,
            interval_s=300,
            item_key=lambda item: "key-x",
            metadata_timeout_s=10,
            emit=lambda *fields: None,
        )
        assert ticks == {}

    def test_new_stamp_restarts_tick_schedule(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_flight, worktree = self._walk(tmp_path, monkeypatch)
        ticks: dict[str, tuple[float, float]] = {"key-1": (50.0, 60.0)}
        observe_in_flight(
            in_flight,
            ticks=ticks,
            now=110.0,
            interval_s=300,
            item_key=lambda item: "key-1",
            metadata_timeout_s=10,
            emit=lambda *fields: None,
        )
        # The stale entry (stamp 50) does not match the live stamp (100), so
        # this observation is the first write of the fresh turn.
        assert ticks == {"key-1": (100.0, 410.0)}
        raw = read_checkpoint(checkpoint_path(worktree / ".git"))
        assert raw is not None
        assert raw["last_step"] == "turn dispatched"

    def test_failed_snapshot_degrades_to_warning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(implementer_checkpoint, "run_git", _failing_run_git)
        item = _make_item(worktree=str(tmp_path / "lane"), stamp=100.0)
        ticks: dict[str, tuple[float, float]] = {}
        with caplog.at_level("WARNING"):
            observe_in_flight(
                {_make_handle(tmp_path): item},
                ticks=ticks,
                now=110.0,
                interval_s=300,
                item_key=lambda item: "key-1",
                metadata_timeout_s=10,
                emit=lambda *fields: None,
            )
        assert "progress snapshot failed" in caplog.text
        assert ticks == {"key-1": (100.0, 410.0)}


class TestClassifyAgentCompletion:
    """Checkpoint life-cycle closure on implementer job completion."""

    def _prepared(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> WorkItem:
        worktree = tmp_path / "lane"
        git_dir = worktree / ".git"
        git_dir.mkdir(parents=True)
        monkeypatch.setattr(implementer_checkpoint, "run_git", _fake_run_git(git_dir=git_dir))
        return _make_item(worktree=str(worktree), stamp=100.0)

    def test_timeout_writes_final_checkpoint_with_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = self._prepared(tmp_path, monkeypatch)
        result = JobResult(ok=False, error="timeout", session_id="sess-1")
        classify_agent_completion(
            item,
            result,
            interval_s=300,
            metadata_timeout_s=10,
            now=900.0,
        )
        assert "_impl_checkpoint_turn_start" not in item.payload
        raw = read_checkpoint(checkpoint_path(Path(item.worktree) / ".git"))
        assert raw is not None
        assert raw["last_step"] == "invocation deadline reached (timeout)"
        assert raw["elapsed_s"] == pytest.approx(800.0)
        assert raw["session_id"] == "sess-1"

    def test_success_discards_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = self._prepared(tmp_path, monkeypatch)
        path = checkpoint_path(Path(item.worktree) / ".git")
        path.write_text("{}", encoding="utf-8")
        classify_agent_completion(
            item,
            JobResult(ok=True),
            interval_s=300,
            metadata_timeout_s=10,
            now=900.0,
        )
        assert "_impl_checkpoint_turn_start" not in item.payload
        assert not path.exists()

    def test_non_timeout_error_discards_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = self._prepared(tmp_path, monkeypatch)
        path = checkpoint_path(Path(item.worktree) / ".git")
        path.write_text("{}", encoding="utf-8")
        classify_agent_completion(
            item,
            JobResult(ok=False, error="agent_error"),
            interval_s=300,
            metadata_timeout_s=10,
            now=900.0,
        )
        assert "_impl_checkpoint_turn_start" not in item.payload
        assert not path.exists()

    def test_unstamped_turn_is_a_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(implementer_checkpoint, "run_git", _raising_run_git)
        item = _make_item(worktree=str(tmp_path / "lane"))
        classify_agent_completion(
            item,
            JobResult(ok=False, error="timeout"),
            interval_s=300,
            metadata_timeout_s=10,
            now=900.0,
        )
        assert "_impl_checkpoint_turn_start" not in item.payload

    def test_zero_interval_timeout_writes_final_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = self._prepared(tmp_path, monkeypatch)
        classify_agent_completion(
            item,
            JobResult(ok=False, error="timeout", session_id="sess-zero"),
            interval_s=0,
            metadata_timeout_s=10,
            now=900.0,
        )
        assert "_impl_checkpoint_turn_start" not in item.payload
        raw = read_checkpoint(checkpoint_path(Path(item.worktree) / ".git"))
        assert raw is not None
        assert raw["last_step"] == "invocation deadline reached (timeout)"
        assert raw["session_id"] == "sess-zero"

    def test_timeout_without_previous_generation_writes_patch_free_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = self._prepared(tmp_path, monkeypatch)

        def timeout(*args: Any, **kwargs: Any) -> _BoundedGitOutput:
            raise subprocess.TimeoutExpired(["git", "diff"], 10)

        monkeypatch.setattr(implementer_checkpoint, "_run_bounded_git_output", timeout)
        classify_agent_completion(
            item,
            JobResult(ok=False, error="timeout"),
            interval_s=0,
            metadata_timeout_s=10,
            now=900.0,
        )

        raw = read_checkpoint(checkpoint_path(Path(item.worktree) / ".git"))
        assert raw is not None
        assert raw["last_step"] == "invocation deadline reached (timeout)"
        assert "patch_filename" not in raw
        assert list((Path(item.worktree) / ".git").glob("*.patch")) == []

    def test_timeout_snapshot_failure_is_best_effort(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(implementer_checkpoint, "run_git", _failing_run_git)
        item = _make_item(worktree=str(tmp_path / "lane"), stamp=100.0)
        with caplog.at_level("WARNING"):
            classify_agent_completion(
                item,
                JobResult(ok=False, error="timeout"),
                interval_s=300,
                metadata_timeout_s=10,
                now=900.0,
            )
        assert "timeout snapshot failed" in caplog.text


class TestApplyTimeoutSessionContinuity:
    """Timeout-result session-id carry-over rules."""

    def _stamped(self) -> WorkItem:
        return _make_item(worktree="/wt", stamp=100.0)

    def _job(self, *, resume_session_id: str | None = "sess-prior") -> AgentJob:
        return AgentJob(
            repo="test-repo",
            issue=1,
            agent="claude",
            model="model",
            prompt_builder=lambda: "",
            cwd=Path("/wt"),
            timeout_s=60,
            session_agent=AGENT_IMPLEMENTER,
            resume_session_id=resume_session_id,
            descr="implement",
        )

    def test_timeout_carries_the_attempted_resume_id(self) -> None:
        result = JobResult(ok=False, error="timeout")
        continued = apply_timeout_session_continuity(
            self._stamped(), result, job=self._job(), interval_s=300
        )
        assert continued.session_id == "sess-prior"

    def test_zero_interval_applies_timeout_session_continuity(self) -> None:
        result = JobResult(ok=False, error="timeout")
        continued = apply_timeout_session_continuity(
            self._stamped(), result, job=self._job(), interval_s=0
        )
        assert continued.session_id == "sess-prior"

    def test_non_timeout_leaves_result_unchanged(self) -> None:
        result = JobResult(ok=False, error="agent_error")
        assert (
            apply_timeout_session_continuity(
                self._stamped(), result, job=self._job(), interval_s=300
            )
            is result
        )

    def test_reported_session_id_wins(self) -> None:
        result = JobResult(ok=False, error="timeout", session_id="reported")
        assert (
            apply_timeout_session_continuity(
                self._stamped(), result, job=self._job(), interval_s=300
            ).session_id
            == "reported"
        )

    def test_fresh_turn_yields_no_id(self) -> None:
        result = JobResult(ok=False, error="timeout")
        assert (
            apply_timeout_session_continuity(
                self._stamped(), result, job=self._job(resume_session_id=None), interval_s=300
            ).session_id
            is None
        )

    def test_unstamped_turn_unchanged(self) -> None:
        item = _make_item(worktree="/wt")
        result = JobResult(ok=False, error="timeout")
        assert (
            apply_timeout_session_continuity(item, result, job=self._job(), interval_s=300)
            is result
        )
