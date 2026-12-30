"""Tests for worktree manager."""

import logging
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest

from hephaestus.agents.workspace import SourceLane
from hephaestus.git import worktree_manager as worktree_manager_module
from hephaestus.git.source_worktree import SourceWorkspaceManager
from hephaestus.git.worktree_manager import (
    BranchWorktreeOwnedError,
    DirectScopeStaleStateError,
    RemoteGitRefreshError,
    WorktreeCreationReceiptError,
    WorktreeDirtyError,
    WorktreeManager,
    consume_implementation_writer_authority,
)
from hephaestus.git.worktree_receipt import WorktreeReceiptDisposition
from hephaestus.utils.file_lock import file_lock


@pytest.fixture(autouse=True)
def _clear_loop_trunk_githash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests independent from automation-loop parent env."""
    monkeypatch.delenv("HEPH_TRUNK_GITHASH", raising=False)


@contextmanager
def _real_handoff(repo_root: Path, issue_number: int) -> Iterator[object]:
    """Yield a handoff held by a real SourceWorkspaceManager context."""
    subprocess.run(
        ["git", "init", str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    source_manager = SourceWorkspaceManager(repo_root, repository="test/repo")
    with source_manager.implementation_writer_handoff(issue_number) as handoff:
        yield handoff


class TestWorktreeManager:
    """Tests for WorktreeManager class."""

    def test_git_metadata_lock_does_not_dirty_checkout(self, tmp_path: Path) -> None:
        """The shared metadata sentinel remains invisible to ``git status``."""
        checkout = tmp_path / "checkout"
        subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True, text=True)

        with file_lock(WorktreeManager.git_metadata_lock_path(checkout)):
            pass

        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        assert status.stdout == ""

    def test_git_metadata_lock_uses_common_dir_for_linked_worktree(self, tmp_path: Path) -> None:
        """Base and linked worktrees share a status-safe Git-metadata sentinel."""
        checkout = tmp_path / "checkout"
        linked = tmp_path / "linked"
        subprocess.run(
            ["git", "init", "--initial-branch", "main", str(checkout)],
            check=True,
            capture_output=True,
            text=True,
        )
        for key, value in (("user.name", "Test User"), ("user.email", "test@example.com")):
            subprocess.run(
                ["git", "config", key, value],
                cwd=checkout,
                check=True,
                capture_output=True,
                text=True,
            )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "initial"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "linked", str(linked)],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )

        base_lock = WorktreeManager.git_metadata_lock_path(checkout)
        assert WorktreeManager.git_metadata_lock_path(linked) == base_lock
        with file_lock(base_lock):
            pass

        for worktree in (checkout, linked):
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=worktree,
                check=True,
                capture_output=True,
                text=True,
            )
            assert status.stdout == ""

    def test_linked_worktree_recovery_uses_source_receipt_path(self, tmp_path: Path) -> None:
        """A linked-worktree recovery record uses the shared receipt path."""
        checkout = tmp_path / "checkout"
        linked = tmp_path / "linked"
        subprocess.run(
            ["git", "init", "--initial-branch", "main", str(checkout)],
            check=True,
            capture_output=True,
            text=True,
        )
        for key, value in (("user.name", "Test User"), ("user.email", "test@example.com")):
            subprocess.run(
                ["git", "config", key, value],
                cwd=checkout,
                check=True,
                capture_output=True,
                text=True,
            )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "initial"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "linked", str(linked)],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )

        source_manager = SourceWorkspaceManager(
            linked,
            repository="test/repo",
            base_dir=tmp_path / "worktrees",
        )
        manager = WorktreeManager(
            repo_root=linked,
            base_dir=source_manager.base_dir,
        )

        recovery = manager._implementation_writer_recovery(
            issue_number=9,
            worktree_path=source_manager.path_for(9, SourceLane.IMPLEMENTATION),
        )

        assert recovery["receipt_path"] == str(
            source_manager._receipt_path(9, SourceLane.IMPLEMENTATION)
        )

    def test_initialization_default_base_dir(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test initialization with default base directory."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"

        manager = WorktreeManager()

        assert manager.repo_root == tmp_path
        assert manager.base_dir == tmp_path / "build" / ".worktrees"
        assert manager.worktrees == {}

    def test_initialization_custom_base_dir(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test initialization with custom base directory."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        custom_dir = tmp_path / "custom_worktrees"

        manager = WorktreeManager(base_dir=custom_dir)

        assert manager.base_dir == custom_dir

    def test_initialization_explicit_repo_root(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """An explicit repo_root is used verbatim and get_repo_root is never consulted."""
        worktree_mocks.repo_root.side_effect = AssertionError(
            "get_repo_root() must not be called when repo_root is explicit"
        )
        other_repo = tmp_path / "other-repo"

        manager = WorktreeManager(repo_root=other_repo)

        assert manager.repo_root == other_repo
        assert manager.base_dir == other_repo / "build" / ".worktrees"
        worktree_mocks.repo_root.assert_not_called()

    def test_create_worktree_success(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test successful worktree creation."""
        worktree_mocks.repo_root.return_value = tmp_path
        # Mock base branch auto-detection
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        # No existing worktree holds this branch (collision check returns None).
        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            worktree_path = manager.create_worktree(123, "123-feature")

        assert worktree_path == manager.base_dir / "issue-123"
        assert manager.worktrees[123] == worktree_path

        # Verify git calls: 1) base branch detection 2) local rev-parse check
        # 3) ls-remote check (branch absent locally) 4) worktree add from base
        assert worktree_mocks.run.call_count == 4
        # Check the worktree add call
        call_args = worktree_mocks.run.call_args[0][0]
        assert call_args[0:2] == ["git", "worktree"]
        assert "123-feature" in call_args

    def test_create_worktree_serializes_git_metadata_mutation(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Independent subprocesses must not race on shared git worktree metadata."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()
        lock_paths: list[Path] = []

        @contextmanager
        def fake_file_lock(path: Path) -> Iterator[None]:
            lock_paths.append(path)
            yield

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch(
                "hephaestus.git.worktree_manager.operation_file_lock",
                side_effect=fake_file_lock,
            ),
        ):
            manager.create_worktree(123, "123-feature")

        assert lock_paths == [manager.repo_root / ".git" / ".hephaestus-git-metadata.lock"]

    def test_direct_scope_worktree_uses_the_exact_verified_sha(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Direct scopes create a fresh branch from their bootstrap SHA only."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        pin = "a" * 40

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_direct_scope_local_branch_exists", return_value=False),
        ):
            result = manager.create_worktree(
                2460,
                "2460-auto-impl",
                base_sha=pin,
                remote_branch_reserved=True,
            )

        assert result == manager.base_dir / "issue-2460"
        assert worktree_mocks.run.call_args.args[0] == [
            "git",
            "worktree",
            "add",
            "-b",
            "2460-auto-impl",
            str(result),
            pin,
        ]

    def test_direct_scope_run_nonce_uses_a_fresh_path_without_reusing_a_stale_one(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A restarted direct run preserves the prior issue worktree."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        stale_path = manager.base_dir / "issue-2460"
        stale_path.mkdir(parents=True)
        run_nonce = "d" * 32

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_direct_scope_local_branch_exists", return_value=False),
        ):
            result = manager.create_worktree(
                2460,
                "2460-auto-impl-direct-" + run_nonce,
                base_sha="a" * 40,
                remote_branch_reserved=True,
                direct_worktree_nonce=run_nonce,
            )

        assert stale_path.exists()
        assert result == manager.base_dir / f"issue-2460-direct-{run_nonce}"
        assert manager.worktrees[f"2460-direct-{run_nonce}"] == result

    def test_adopted_direct_pr_reuses_its_matching_nonce_writer(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A later adopted-PR pass can reclaim its managed direct writer."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        run_nonce = "d" * 32
        branch = f"2460-auto-impl-direct-{run_nonce}"
        expected = manager.base_dir / f"issue-2460-direct-{run_nonce}"

        with patch.object(manager, "_worktree_holding_branch", return_value=expected):
            result = manager.create_worktree(
                2460,
                branch,
                direct_worktree_nonce=run_nonce,
            )

        assert result == expected
        assert manager.worktrees[f"2460-direct-{run_nonce}"] == expected

    @pytest.mark.parametrize("writer_state", ["clean", "dirty"])
    def test_adopted_direct_pr_refuses_a_different_branch_at_its_writer_path(
        self, worktree_mocks: Any, tmp_path: Any, writer_state: str
    ) -> None:
        """A direct recovery never repurposes a registered writer for another branch."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        run_nonce = "d" * 32
        branch = f"2460-auto-impl-direct-{run_nonce}"
        expected = manager.base_dir / f"issue-2460-direct-{run_nonce}"
        expected.mkdir(parents=True)

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(
                manager,
                "_registered_worktree_at_path",
                return_value={
                    "path": str(expected),
                    "branch": "refs/heads/unrelated-writer",
                },
            ),
            patch(
                "hephaestus.git.worktree_manager.is_clean_working_tree",
                return_value=writer_state == "clean",
            ) as clean,
            pytest.raises(BranchWorktreeOwnedError) as raised,
        ):
            manager.create_worktree(
                2460,
                branch,
                direct_worktree_nonce=run_nonce,
            )

        assert raised.value.branch == branch
        assert raised.value.owner_path == expected
        assert manager.worktrees == {}
        clean.assert_not_called()
        worktree_mocks.run.assert_not_called()

    @pytest.mark.parametrize(
        ("holder", "local_branch", "predicate"),
        [
            (None, True, "local_ref"),
            (Path("/tmp/holder"), False, "branch_holder"),
        ],
    )
    def test_direct_scope_stale_state_is_typed(
        self,
        worktree_mocks: Any,
        tmp_path: Any,
        holder: Path | None,
        local_branch: bool,
        predicate: str,
    ) -> None:
        """Deterministic stale local state names its failed predicate (#2905)."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        branch = "2460-auto-impl-direct-abc123"

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=holder),
            patch.object(manager, "_direct_scope_local_branch_exists", return_value=local_branch),
            pytest.raises(DirectScopeStaleStateError) as raised,
        ):
            manager.create_worktree(
                2460,
                branch,
                base_sha="a" * 40,
                remote_branch_reserved=True,
            )

        assert raised.value.predicate == predicate
        assert raised.value.branch == branch
        assert manager.worktrees == {}
        worktree_mocks.run.assert_not_called()

    def test_direct_scope_rejects_refresh_before_any_git_mutation(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A direct pin is never refreshed into a different base revision."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        with pytest.raises(RuntimeError, match="direct scope base pin invalid"):
            manager.create_worktree(2463, "2463-auto-impl", base_sha="a" * 40, refresh_base=True)

        worktree_mocks.run.assert_not_called()

    def test_direct_scope_propagates_local_branch_probe_failure(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A direct scope never treats an unavailable local probe as absent."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.side_effect = [
            Mock(returncode=1, stdout=""),
            subprocess.TimeoutExpired(["git", "ls-remote"], timeout=5),
        ]
        manager = WorktreeManager()

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            pytest.raises(RuntimeError, match="Failed to create worktree"),
        ):
            manager.create_worktree(
                2461,
                "2461-auto-impl",
                base_sha="a" * 40,
                remote_branch_reserved=True,
            )

        assert all("worktree add" not in call.args[0] for call in worktree_mocks.run.call_args_list)

    def test_direct_scope_preserves_concurrently_created_worktree_on_add_failure(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A loser of the direct creation race never removes the winner's worktree."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-2462"

        def concurrent_creator(path: Path, *_: Any, **__: Any) -> None:
            path.mkdir(parents=True)
            raise RuntimeError("branch was created by another process")

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_direct_scope_local_branch_exists", return_value=False),
            patch.object(manager, "_add_worktree_for_branch", side_effect=concurrent_creator),
            pytest.raises(RuntimeError, match="Failed to create worktree"),
        ):
            manager.create_worktree(
                2462,
                "2462-auto-impl",
                base_sha="a" * 40,
                remote_branch_reserved=True,
            )

        assert worktree_path.exists()
        argvs = [call.args[0] for call in worktree_mocks.run.call_args_list]
        assert ["git", "worktree", "remove", "--force", str(worktree_path)] not in argvs

    def test_isolated_review_uses_next_available_checkout_without_replacing_a_preserved_one(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A cold-start direct review allocates around a preserved checkout."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "review-pr-2500"
        worktree_path.mkdir(parents=True)

        created = manager.create_worktree(2500, "2500-auto-impl", isolated=True)

        assert created == manager.base_dir / "review-pr-2500-1"
        assert worktree_path.exists()
        assert all(
            "worktree remove" not in call.args[0] for call in worktree_mocks.run.call_args_list
        )

    def test_isolated_review_skips_clean_and_dirty_preserved_checkout_generations(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A fresh manager never reuses either kind of preserved review checkout."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        clean = manager.base_dir / "review-pr-2500"
        dirty = manager.base_dir / "review-pr-2500-1"
        clean.mkdir(parents=True)
        dirty.mkdir(parents=True)
        (dirty / "uncommitted-fix").write_text("retain me")

        created = manager.create_worktree(2500, "2500-auto-impl", isolated=True)

        assert created == manager.base_dir / "review-pr-2500-2"
        assert clean.exists()
        assert (dirty / "uncommitted-fix").read_text() == "retain me"

    def test_isolated_review_skips_a_registered_missing_checkout(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A cold-start recovery does not collide with a prunable Git worktree."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        registered = manager.base_dir / "review-pr-2500"

        with patch.object(manager, "list_worktrees", return_value=[{"path": str(registered)}]):
            created = manager.create_worktree(2500, "2500-auto-impl", isolated=True)

        assert created == manager.base_dir / "review-pr-2500-1"
        assert all(
            "worktree remove" not in call.args[0] and "worktree prune" not in call.args[0]
            for call in worktree_mocks.run.call_args_list
        )

    def test_isolated_review_add_failure_never_removes_a_concurrently_created_checkout(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A failed isolated add cannot delete a competing recovery checkout."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "review-pr-2500"

        def concurrent_creator(path: Path, *_: Any, **__: Any) -> None:
            path.mkdir(parents=True)
            raise RuntimeError("another coordinator claimed the checkout")

        with (
            patch.object(
                manager,
                "_add_isolated_worktree_for_branch",
                side_effect=concurrent_creator,
            ),
            pytest.raises(RuntimeError, match="Failed to create worktree"),
        ):
            manager.create_worktree(2500, "2500-auto-impl", isolated=True)

        assert worktree_path.exists()
        assert all(
            "worktree remove" not in call.args[0] for call in worktree_mocks.run.call_args_list
        )

    def test_isolated_review_generation_uses_a_fresh_checkout_path(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A recovery review is distinct from its preserved predecessor."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        worktree_path = manager.create_worktree(
            2500,
            "2500-auto-impl",
            isolated=True,
            isolated_generation=1,
        )

        assert worktree_path == manager.base_dir / "review-pr-2500-1"
        assert manager.worktrees["review-pr-2500-1"] == worktree_path

    def test_create_worktree_default_branch_name(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test worktree creation with default branch name."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        manager.create_worktree(456)

        # Should use default branch name
        call_args = worktree_mocks.run.call_args[0][0]
        assert "456-auto" in call_args

    def test_create_worktree_already_exists(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test creating worktree when already exists."""
        worktree_mocks.repo_root.return_value = tmp_path
        # Mock base branch auto-detection
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            # Create first worktree
            path1 = manager.create_worktree(123, "123-feature")

            # Try to create same worktree again
            path2 = manager.create_worktree(123, "123-feature")

        assert path1 == path2
        # First creation: base detection, local rev-parse, ls-remote (branch
        # absent locally), worktree add. Second creation returns early.
        assert worktree_mocks.run.call_count == 4

    @patch("hephaestus.git.worktree_manager.shutil.rmtree")
    def test_create_worktree_removes_stale_directory(
        self, mock_rmtree: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Test that stale directories are removed before creation."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        # Create mock path that exists
        with patch.object(Path, "exists", return_value=True):
            manager.create_worktree(123, "123-feature")

        # Should try git worktree remove first
        git_remove_calls = [
            c
            for c in worktree_mocks.run.call_args_list
            if "worktree" in c[0][0] and "remove" in c[0][0]
        ]
        assert len(git_remove_calls) >= 1

        # Should call prune after
        prune_calls = [c for c in worktree_mocks.run.call_args_list if "prune" in c[0][0]]
        assert len(prune_calls) >= 1

    def test_impl_writer_preserves_registered_foreign_checkout_before_cleanup(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A foreign deterministic writer is never removed before ownership is checked."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        writer = manager.base_dir / "auto-31-impl"
        writer.mkdir(parents=True)

        with (
            patch.object(manager, "_registered_worktree_at_path") as registered,
            patch.object(manager, "_remove_worktree_path_forcefully") as remove,
            pytest.raises(WorktreeCreationReceiptError, match="already registered"),
            _real_handoff(tmp_path, 31) as handoff,
        ):
            registered.return_value = {
                "path": str(writer),
                "branch": "refs/heads/foreign-writer",
            }
            manager.create_worktree(
                31,
                "31-auto",
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

        remove.assert_not_called()
        assert writer.exists()

    def test_worktree_holds_no_work_accepts_base_names_in_either_form(self, tmp_path: Path) -> None:
        """Detection yields ``main`` or ``origin/main``; both name one ref.

        Prefixing the detected base unconditionally produced
        ``refs/remotes/origin/origin/main``, which Git rejects. The helper then
        reported "holds work" for a clean checkout and the issue stayed blocked.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        for key, value in (("user.email", "t@e.invalid"), ("user.name", "T")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        (repo / "f.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "first"], check=True)
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", head],
            check=True,
        )
        writer = tmp_path / "writer"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "9-auto-impl", str(writer)],
            check=True,
        )

        for detected in ("main", "origin/main"):
            manager = WorktreeManager(repo_root=repo, base_branch=detected)
            assert manager._base_ref(timeout=None) == "refs/remotes/origin/main"
            assert manager._worktree_holds_no_work(writer, timeout=None) is True

    def test_base_ref_passes_raw_sha_through_unchanged(self, tmp_path: Path) -> None:
        """A raw SHA base must reach the rev-list comparison unmangled.

        The automation loop pins the base to a full commit SHA for the loop-start
        trunk fallback (and the worker pool passes it as ``base_branch=``).
        Rewriting it as ``refs/remotes/origin/<sha>`` produced a nonexistent
        ref and made the receipt lane raise "unknown revision" on every such
        launch.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        for key, value in (("user.email", "t@e.invalid"), ("user.name", "T")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        (repo / "f.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "first"], check=True)
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        writer = tmp_path / "writer"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "9-auto-impl", str(writer)],
            check=True,
        )

        # Explicit base_branch=<raw sha> (worker pool path).
        manager = WorktreeManager(repo_root=repo, base_branch=head)
        assert manager._base_ref(timeout=None) == head
        assert manager._worktree_holds_no_work(writer, timeout=None) is True

        # Loop-trunk fallback: trunk_githash yields the same shape.
        loop_trunk = WorktreeManager(repo_root=repo, trunk_githash=head)
        assert loop_trunk._base_ref(timeout=None) == head
        assert loop_trunk._worktree_holds_no_work(writer, timeout=None) is True

    def test_worktree_holds_no_work_accepts_a_clean_checkout_at_the_base(
        self, tmp_path: Path
    ) -> None:
        """A clean checkout with no commits beyond the base holds nothing."""
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        for key, value in (("user.email", "t@e.invalid"), ("user.name", "T")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        (repo / "f.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "first"], check=True)
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", head],
            check=True,
        )
        writer = tmp_path / "writer"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "9-auto-impl", str(writer)],
            check=True,
        )

        manager = WorktreeManager(repo_root=repo, base_branch="main")
        assert manager._worktree_holds_no_work(writer, timeout=None) is True

        # One local commit is work, and it must never be discarded.
        (writer / "f.txt").write_text("two\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(writer), "commit", "-qam", "work"], check=True)
        assert manager._worktree_holds_no_work(writer, timeout=None) is False

        # An uncommitted change is also work.
        (writer / "f.txt").write_text("three\n", encoding="utf-8")
        assert manager._worktree_holds_no_work(writer, timeout=None) is False

    def test_impl_writer_keeps_an_interrupted_checkout_that_holds_work(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A leftover checkout with work is preserved and still blocks."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager(
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )
        leftover = tmp_path / "leftover"

        with (
            patch.object(manager, "_registered_worktree_at_path", return_value=None),
            patch.object(manager, "_worktree_holding_branch", return_value=leftover),
            patch.object(manager, "_worktree_holds_no_work", return_value=False),
            patch.object(manager, "_remove_worktree_path_forcefully") as remove,
            pytest.raises(RuntimeError, match="unowned worktree"),
            _real_handoff(tmp_path, 32) as handoff,
        ):
            manager.create_worktree(
                32,
                "32-auto",
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

        remove.assert_not_called()

    @pytest.mark.parametrize("branch_location", ["local", "remote"])
    def test_impl_writer_rejects_unowned_branch_reuse(
        self,
        branch_location: str,
        worktree_mocks: Any,
        tmp_path: Path,
    ) -> None:
        """A new writer lane cannot mint ownership for an existing branch."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager(
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )

        def branch_lookup(argv: list[str], **_kwargs: Any) -> Mock:
            if argv[1] == "show-ref":
                return Mock(returncode=0 if branch_location == "local" else 1, stdout="")
            if argv[1] == "remote":
                return Mock(returncode=0, stdout="origin\n")
            return Mock(
                returncode=0,
                stdout="deadbeef\trefs/heads/32-auto\n" if branch_location == "remote" else "",
            )

        with (
            patch.object(manager, "_registered_worktree_at_path", return_value=None),
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch("hephaestus.git.worktree_manager.run", side_effect=branch_lookup),
            patch.object(manager, "_add_worktree_for_branch") as add,
            pytest.raises(RuntimeError, match="unowned"),
            _real_handoff(tmp_path, 32) as handoff,
        ):
            manager.create_worktree(
                32,
                "32-auto",
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

        add.assert_not_called()

    def test_impl_writer_accepts_its_reserved_direct_remote_branch(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A direct reservation does not look like a foreign writer branch."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager(
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )
        pin = "a" * 40

        def branch_lookup(argv: list[str], **_kwargs: Any) -> Mock:
            if argv[1] == "show-ref":
                return Mock(returncode=1, stdout="")
            if argv[1] == "remote":
                return Mock(returncode=0, stdout="origin\n")
            return Mock(returncode=0, stdout=f"{pin}\trefs/heads/33-auto\n")

        with (
            patch.object(manager, "_registered_worktree_at_path", return_value=None),
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch("hephaestus.git.worktree_manager.run", side_effect=branch_lookup),
            patch.object(manager, "_add_worktree_for_branch") as add,
            patch.object(manager, "_mint_writer_authority"),
            _real_handoff(tmp_path, 33) as handoff,
        ):
            result = manager.create_worktree(
                33,
                "33-auto",
                base_sha=pin,
                remote_branch_reserved=True,
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

        assert result == manager.base_dir / "auto-33-impl"
        add.assert_called_once_with(
            result,
            "33-auto",
            base_sha=pin,
            timeout=None,
        )

    def test_impl_writer_rejects_a_changed_direct_remote_reservation(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A remote writer ref must still match the direct reservation pin."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager(
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )
        pin = "a" * 40

        def branch_lookup(argv: list[str], **_kwargs: Any) -> Mock:
            if argv[1] == "show-ref":
                return Mock(returncode=1, stdout="")
            if argv[1] == "remote":
                return Mock(returncode=0, stdout="origin\n")
            return Mock(returncode=0, stdout=f"{'b' * 40}\trefs/heads/33-auto\n")

        with (
            patch.object(manager, "_registered_worktree_at_path", return_value=None),
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch("hephaestus.git.worktree_manager.run", side_effect=branch_lookup),
            patch.object(manager, "_add_worktree_for_branch") as add,
            pytest.raises(WorktreeCreationReceiptError, match="reservation changed"),
            _real_handoff(tmp_path, 33) as handoff,
        ):
            manager.create_worktree(
                33,
                "33-auto",
                base_sha=pin,
                remote_branch_reserved=True,
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

        add.assert_not_called()

    def test_impl_writer_authority_is_process_local_and_has_no_sidecar(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A fresh writer authority is not a mutable file in build/.worktrees."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        writer = manager.base_dir / "auto-33-impl"
        writer.mkdir(parents=True)

        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=[Mock(stdout="33-auto\n"), Mock(stdout="a" * 40 + "\n")],
        ):
            authority = manager._mint_writer_authority(
                issue_number=33,
                branch_name="33-auto",
                worktree_path=writer,
                timeout=None,
            )

        assert manager.implementation_writer_authority(writer) == authority
        assert not list(manager.base_dir.glob("*.creation.json"))

    def test_recreated_writer_authority_stays_with_its_creating_manager(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A later writer creation cannot receive an earlier manager's token."""
        worktree_mocks.repo_root.return_value = tmp_path
        writer = tmp_path / "build" / ".worktrees" / "auto-33-impl"
        writer.mkdir(parents=True)
        first_manager = WorktreeManager(base_dir=writer.parent)
        second_manager = WorktreeManager(base_dir=writer.parent)

        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=[
                Mock(stdout="33-auto\n"),
                Mock(stdout="a" * 40 + "\n"),
                Mock(stdout="33-auto\n"),
                Mock(stdout="a" * 40 + "\n"),
            ],
        ):
            first = first_manager._mint_writer_authority(
                issue_number=33,
                branch_name="33-auto",
                worktree_path=writer,
                timeout=None,
            )
            second = second_manager._mint_writer_authority(
                issue_number=33,
                branch_name="33-auto",
                worktree_path=writer,
                timeout=None,
            )

        assert second != first
        assert second_manager.implementation_writer_authority(writer) == second
        with pytest.raises(WorktreeCreationReceiptError, match="invalid or stale"):
            consume_implementation_writer_authority(
                first,
                issue_number=33,
                branch="33-auto",
                path=writer,
                revision="a" * 40,
            )

    def test_authenticated_adoption_uses_controlled_transport_before_path_replacement(
        self, tmp_path: Path
    ) -> None:
        """A remote-head mismatch preserves the writer before path replacement."""
        expected_head = "a" * 40
        writer = tmp_path / "build" / ".worktrees" / "auto-35-impl"
        writer.mkdir(parents=True)
        manager = WorktreeManager(
            repo_root=tmp_path,
            base_dir=writer.parent,
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )

        with (
            patch(
                "hephaestus.git.worktree_manager.run",
                side_effect=[Mock(stdout=""), Mock(stdout="b" * 40 + "\n")],
            ) as run_mock,
            patch.object(manager, "_remove_worktree_path_forcefully") as remove,
            pytest.raises(WorktreeCreationReceiptError, match="head changed"),
        ):
            manager._add_authenticated_adopted_implementation_writer(
                issue_number=35,
                branch_name="35-adopted",
                worktree_path=writer,
                expected_head=expected_head,
                timeout=60,
            )

        fetch_call = run_mock.call_args_list[0]
        assert fetch_call.args[0] == [
            "git",
            "-c",
            "credential.helper=/trusted/helper",
            "fetch",
            "--no-tags",
            "origin",
            "+refs/heads/35-adopted:refs/remotes/origin/35-adopted",
        ]
        assert fetch_call.kwargs["env"] == {"GIT_ASKPASS": "/trusted/askpass"}
        remove.assert_not_called()
        assert writer.exists()

    def test_authenticated_adoption_head_drift_revokes_minted_authority(
        self, tmp_path: Path
    ) -> None:
        """A stale adopted head cannot leave a reusable writer authority."""
        expected_head = "a" * 40
        observed_head = "b" * 40
        writer = tmp_path / "build" / ".worktrees" / "auto-35-impl"
        writer.mkdir(parents=True)
        manager = WorktreeManager(repo_root=tmp_path, base_dir=writer.parent)
        path = writer.resolve()
        manager._pending_implementation_adoptions[path] = (
            worktree_manager_module._ImplementationWriterAuthorityRecord(
                issue_number=35,
                branch="35-adopted",
                path=path,
                revision=expected_head,
            )
        )

        with (
            patch(
                "hephaestus.git.worktree_manager.run",
                side_effect=[Mock(stdout="35-adopted\n"), Mock(stdout=observed_head + "\n")],
            ),
            pytest.raises(WorktreeCreationReceiptError, match="head changed"),
        ):
            manager.mint_adopted_implementation_writer_authority(
                issue_number=35,
                branch_name="35-adopted",
                worktree_path=writer,
                expected_head=expected_head,
                timeout=60,
            )

        assert path not in manager._pending_implementation_adoptions
        # The revoked adoption must not yield a usable authority. The path holds
        # no attached checkout, so a re-mint cannot derive an issue number.
        with pytest.raises(WorktreeCreationReceiptError, match="not an attached checkout"):
            manager.implementation_writer_authority(writer)

    @pytest.mark.parametrize(
        "reserved_remote_branch_sha", [None, "a" * 40], ids=["fresh", "direct"]
    )
    def test_implementation_writer_remote_probe_uses_controlled_transport(
        self,
        tmp_path: Path,
        reserved_remote_branch_sha: str | None,
    ) -> None:
        """Fresh and direct writers probe origin with authenticated transport."""
        manager = WorktreeManager(
            repo_root=tmp_path,
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )
        remote_head = reserved_remote_branch_sha or ""

        def fake_run(argv: list[str], **_kwargs: Any) -> Mock:
            if argv[1] == "show-ref":
                return Mock(returncode=1, stdout="")
            if argv[1] == "remote":
                return Mock(returncode=0, stdout="origin\n")
            return Mock(
                returncode=0,
                stdout=(f"{remote_head}\trefs/heads/35-auto\n" if remote_head else ""),
            )

        with patch("hephaestus.git.worktree_manager.run", side_effect=fake_run) as run_mock:
            assert (
                manager._implementation_writer_branch_exists(
                    "35-auto",
                    reserved_remote_branch_sha=reserved_remote_branch_sha,
                    timeout=60,
                )
                is False
            )

        remote_call = run_mock.call_args_list[-1]
        assert remote_call.args[0] == [
            "git",
            "-c",
            "credential.helper=/trusted/helper",
            "ls-remote",
            "--heads",
            "origin",
            "35-auto",
        ]
        assert remote_call.kwargs["env"] == {"GIT_ASKPASS": "/trusted/askpass"}

    def test_authenticated_adoption_preserves_unheld_local_branch_with_commits(
        self, tmp_path: Path
    ) -> None:
        """Adoption never resets an unheld local branch that differs from origin."""
        expected_head = "a" * 40
        writer = tmp_path / "build" / ".worktrees" / "auto-35-impl"
        writer.mkdir(parents=True)
        manager = WorktreeManager(
            repo_root=tmp_path,
            base_dir=writer.parent,
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )

        with (
            patch(
                "hephaestus.git.worktree_manager.run",
                side_effect=[
                    Mock(stdout=""),
                    Mock(stdout=expected_head + "\n"),
                    Mock(returncode=0, stdout=""),
                    Mock(stdout="b" * 40 + "\n"),
                ],
            ),
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_registered_worktree_at_path", return_value=None),
            patch(
                "hephaestus.git.worktree_manager.is_clean_working_tree",
                return_value=True,
            ),
            patch.object(manager, "_remove_worktree_path_forcefully") as remove,
            pytest.raises(WorktreeCreationReceiptError, match="local branch changed"),
        ):
            manager._add_authenticated_adopted_implementation_writer(
                issue_number=35,
                branch_name="35-adopted",
                worktree_path=writer,
                expected_head=expected_head,
                timeout=60,
            )

        remove.assert_not_called()
        assert writer.exists()

    def test_registered_writer_same_path_requires_authenticated_adoption(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A registered writer is reusable only through exact authenticated adoption."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        writer = manager.base_dir / "auto-36-impl"
        writer.mkdir(parents=True)

        with (
            patch.object(
                manager,
                "_registered_worktree_at_path",
                return_value={"path": str(writer), "branch": "refs/heads/36-adopted"},
            ),
            patch.object(manager, "_remove_worktree_path_forcefully") as remove,
            pytest.raises(WorktreeCreationReceiptError, match="already registered"),
            _real_handoff(tmp_path, 36) as handoff,
        ):
            manager.create_worktree(
                36,
                "36-adopted",
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

        remove.assert_not_called()
        assert writer.exists()

        expected_head = "a" * 40
        authenticated_manager = WorktreeManager(
            repo_root=tmp_path,
            base_dir=writer.parent,
            remote_git_env={"GIT_ASKPASS": "/trusted/askpass"},
            remote_git_config=("-c", "credential.helper=/trusted/helper"),
        )
        with (
            patch(
                "hephaestus.git.worktree_manager.run",
                side_effect=[
                    Mock(stdout=""),
                    Mock(stdout=expected_head + "\n"),
                    Mock(returncode=1, stdout=""),
                    Mock(stdout=""),
                    Mock(stdout="36-adopted\n"),
                    Mock(stdout=expected_head + "\n"),
                ],
            ) as run_mock,
            patch.object(
                authenticated_manager,
                "_worktree_holding_branch",
                return_value=writer,
            ),
            patch.object(
                authenticated_manager,
                "_registered_worktree_at_path",
                return_value={"path": str(writer), "branch": "refs/heads/36-adopted"},
            ),
            patch(
                "hephaestus.git.worktree_manager.is_clean_working_tree",
                return_value=True,
            ),
            patch.object(
                authenticated_manager, "_remove_worktree_path_forcefully"
            ) as authenticated_remove,
        ):
            authenticated_manager._add_authenticated_adopted_implementation_writer(
                issue_number=36,
                branch_name="36-adopted",
                worktree_path=writer,
                expected_head=expected_head,
                timeout=60,
            )

        authenticated_remove.assert_called_once_with(writer, timeout=60)
        assert run_mock.call_args_list[3].args[0] == [
            "git",
            "worktree",
            "add",
            "-B",
            "36-adopted",
            str(writer),
            expected_head,
        ]
        pending = authenticated_manager._pending_implementation_adoptions[writer.resolve()]
        assert pending.revision == expected_head

    def test_impl_writer_rejects_uncertain_branch_ownership(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """A lookup failure cannot make an existing writer branch appear absent."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        with (
            patch.object(manager, "_registered_worktree_at_path", return_value=None),
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch(
                "hephaestus.git.worktree_manager.run",
                side_effect=subprocess.TimeoutExpired(["git", "show-ref"], 1),
            ),
            pytest.raises(WorktreeCreationReceiptError, match="cannot safely verify"),
            _real_handoff(tmp_path, 34) as handoff,
        ):
            manager.create_worktree(
                34,
                "34-auto",
                source_lane="impl",
                implementation_writer_handoff=handoff,
            )

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=False)
    def test_create_worktree_reuses_registered_dirty_existing_path(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A rerun must preserve dirty work left in build/.worktrees/issue-N."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1109"
        worktree_path.mkdir(parents=True)
        (worktree_path / "changed.py").write_text("dirty work")
        scratch = worktree_path / ".claude-prompt-1109.md"
        scratch.write_text("generated prompt")

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(
                manager,
                "list_worktrees",
                return_value=[{"path": str(worktree_path), "branch": "refs/heads/1109-auto"}],
            ),
            patch.object(manager, "_add_worktree_for_branch") as mock_add,
        ):
            result = manager.create_worktree(1109, "1109-auto")

        assert result == worktree_path
        assert manager.worktrees[1109] == worktree_path
        assert not scratch.exists()
        assert (worktree_path / "changed.py").exists()
        mock_add.assert_not_called()

    def test_create_worktree_refuses_non_worktree_path_with_contents(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Unknown non-empty directories are preserved instead of rmtree'd."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1109"
        worktree_path.mkdir(parents=True)
        (worktree_path / "local-file.txt").write_text("do not delete")

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "list_worktrees", return_value=[]),
            pytest.raises(RuntimeError, match="not a registered git worktree"),
        ):
            manager.create_worktree(1109, "1109-auto")

        assert (worktree_path / "local-file.txt").exists()

    def test_create_worktree_extends_remote_branch(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Branch absent locally but on origin → extend origin/<branch> (#1018)."""
        worktree_mocks.repo_root.return_value = tmp_path

        # base_branch is never accessed on the remote-extend path, so no
        # symbolic-ref detection call fires: order is rev-parse, ls-remote,
        # fetch, worktree-add.
        rev_parse = MagicMock(returncode=1)  # branch NOT present locally
        ls_remote = MagicMock(
            returncode=0,
            stdout="deadbeef\trefs/heads/768-auto-impl\n",  # present on origin
        )
        fetch = MagicMock(returncode=0)
        add = MagicMock(returncode=0)
        worktree_mocks.run.side_effect = [rev_parse, ls_remote, fetch, add]

        manager = WorktreeManager()
        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            manager.create_worktree(768, "768-auto-impl")

        argvs = [c[0][0] for c in worktree_mocks.run.call_args_list]
        # A single-branch clone does not materialize a remote-tracking ref for
        # ``git fetch origin <branch>``; fetch the ref explicitly because the
        # next command must resolve ``origin/<branch>`` locally.
        fetch_argv = next(a for a in argvs if a[:2] == ["git", "fetch"])
        assert fetch_argv == [
            "git",
            "fetch",
            "origin",
            "+refs/heads/768-auto-impl:refs/remotes/origin/768-auto-impl",
        ]
        # The worktree-add must use origin/<branch>, NOT the base branch.
        add_argv = next(a for a in argvs if a[:3] == ["git", "worktree", "add"])
        assert add_argv == [
            "git",
            "worktree",
            "add",
            "-b",
            "768-auto-impl",
            str(manager.base_dir / "issue-768"),
            "origin/768-auto-impl",
        ]

    def test_create_worktree_falls_back_to_base_when_no_remote_branch(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Branch absent locally AND on origin → new branch from base (#1018)."""
        worktree_mocks.repo_root.return_value = tmp_path

        # The base path accesses self.base_branch, which lazily triggers
        # symbolic-ref detection AFTER the rev-parse and ls-remote checks.
        rev_parse = MagicMock(returncode=1)  # not local
        ls_remote = MagicMock(returncode=0, stdout="")  # not on origin
        detect = MagicMock(stdout="origin/main")
        add = MagicMock(returncode=0)
        worktree_mocks.run.side_effect = [rev_parse, ls_remote, detect, add]

        manager = WorktreeManager()
        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            manager.create_worktree(999, "999-auto-impl")

        add_argv = next(
            c[0][0]
            for c in worktree_mocks.run.call_args_list
            if c[0][0][:3] == ["git", "worktree", "add"]
        )
        # New-branch-from-base path preserved.
        assert "-b" in add_argv
        assert "999-auto-impl" in add_argv
        assert "origin/main" in add_argv

    def test_create_worktree_threads_timeout_to_git_commands(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """create_worktree bounds local git probes and worktree creation."""
        worktree_mocks.repo_root.return_value = tmp_path
        rev_parse = MagicMock(returncode=1)
        ls_remote = MagicMock(returncode=0, stdout="")
        detect = MagicMock(stdout="origin/main")
        add = MagicMock(returncode=0)
        worktree_mocks.run.side_effect = [rev_parse, ls_remote, detect, add]
        manager = WorktreeManager()

        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            manager.create_worktree(999, "999-auto-impl", timeout=42)

        assert [call.kwargs["timeout"] for call in worktree_mocks.run.call_args_list] == [
            42,
            42,
            42,
            42,
        ]

    def test_create_worktree_prefers_local_branch_over_remote(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A locally-present branch is reused without any ls-remote call (#1018)."""
        worktree_mocks.repo_root.return_value = tmp_path

        # Local branch present → reuse path; base_branch is never accessed, so
        # there is no detection call and no ls-remote: order is rev-parse, add.
        rev_parse = MagicMock(returncode=0)  # branch present locally
        add = MagicMock(returncode=0)
        worktree_mocks.run.side_effect = [rev_parse, add]

        manager = WorktreeManager()
        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            manager.create_worktree(123, "123-feature")

        argvs = [c[0][0] for c in worktree_mocks.run.call_args_list]
        assert not any("ls-remote" in a for a in argvs)

    def test_create_worktree_failure(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test worktree creation failure."""
        worktree_mocks.repo_root.return_value = tmp_path
        # First call is base-branch detection (symbolic-ref) — must succeed.
        # All subsequent calls (rev-parse, worktree add) raise CalledProcessError.
        success_result = MagicMock()
        success_result.stdout = "origin/main"
        worktree_mocks.run.side_effect = [
            success_result,  # symbolic-ref → succeeds (base branch detected)
            subprocess.CalledProcessError(1, "git"),  # rev-parse check for branch
        ]

        manager = WorktreeManager()

        with pytest.raises(RuntimeError, match="Failed to create worktree"):
            manager.create_worktree(123, "123-feature")

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_remove_worktree_success(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Test successful worktree removal."""
        worktree_mocks.repo_root.return_value = tmp_path
        # Mock base branch auto-detection
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        # Add worktree to tracked list (directory must exist on disk so removal
        # runs `git worktree remove` rather than the idempotent already-gone path).
        worktree_path = manager.base_dir / "issue-123"
        worktree_path.mkdir(parents=True)
        manager.worktrees[123] = worktree_path

        manager.remove_worktree(123)

        assert 123 not in manager.worktrees
        # Detection is lazy: only the remove call should fire here.
        assert worktree_mocks.run.call_count == 1
        call_args = worktree_mocks.run.call_args[0][0]
        assert call_args[0:3] == ["git", "worktree", "remove"]

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_remove_worktree_force(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Test forced worktree removal."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        worktree_path = manager.base_dir / "issue-123"
        worktree_path.mkdir(parents=True)
        manager.worktrees[123] = worktree_path

        manager.remove_worktree(123, force=True)

        call_args = worktree_mocks.run.call_args[0][0]
        assert "--force" in call_args

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_remove_worktree_threads_timeout(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """remove_worktree bounds the clean check and git worktree remove."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        worktree_path = manager.base_dir / "issue-123"
        worktree_path.mkdir(parents=True)
        manager.worktrees[123] = worktree_path

        manager.remove_worktree(123, timeout=42)

        mock_clean.assert_called_once_with(worktree_path, timeout=42)
        assert worktree_mocks.run.call_args.kwargs["timeout"] == 42

    def test_remove_worktree_not_found(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test removing non-existent worktree."""
        worktree_mocks.repo_root.return_value = tmp_path
        # Mock base branch auto-detection
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        # Should not crash
        manager.remove_worktree(999)

        # Detection is lazy and remove() short-circuits when not tracked,
        # so no git calls fire.
        assert worktree_mocks.run.call_count == 0

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_remove_worktree_failure(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Test worktree removal failure."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        worktree_path = manager.base_dir / "issue-123"
        worktree_path.mkdir(parents=True)
        manager.worktrees[123] = worktree_path

        worktree_mocks.run.side_effect = subprocess.CalledProcessError(1, "git")

        with pytest.raises(RuntimeError, match="Failed to remove worktree"):
            manager.remove_worktree(123)

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=False)
    def test_remove_worktree_dirty_raises(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Removing a dirty worktree without force raises WorktreeDirtyError."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        worktree_path = manager.base_dir / "issue-42"
        worktree_path.mkdir(parents=True)
        manager.worktrees[42] = worktree_path

        with pytest.raises(WorktreeDirtyError) as exc_info:
            manager.remove_worktree(42)

        assert exc_info.value.issue_number == 42
        assert exc_info.value.path == worktree_path
        # git worktree remove should NOT have been called
        remove_calls = [
            call
            for call in worktree_mocks.run.call_args_list
            if len(call[0][0]) >= 3 and call[0][0][:3] == ["git", "worktree", "remove"]
        ]
        assert remove_calls == []

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=False)
    def test_cleanup_all_preserves_dirty_worktree(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """cleanup_all skips dirty worktrees and records them in self.preserved."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        dirty_path = manager.base_dir / "issue-1"
        dirty_path.mkdir(parents=True)
        manager.worktrees[1] = dirty_path

        manager.cleanup_all()

        assert len(manager.preserved) == 1
        assert manager.preserved[0] == (1, dirty_path)

    def test_get_worktree(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test getting worktree path."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        worktree_path = manager.base_dir / "issue-123"
        manager.worktrees[123] = worktree_path

        assert manager.get_worktree(123) == worktree_path
        assert manager.get_worktree(999) is None

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_cleanup_all(self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test cleaning up all worktrees."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        # Add multiple worktrees (dirs must exist so each runs a real removal).
        for num in (123, 456, 789):
            path = manager.base_dir / f"issue-{num}"
            path.mkdir(parents=True)
            manager.worktrees[num] = path

        manager.cleanup_all()

        # All should be removed
        assert len(manager.worktrees) == 0
        # Should call git worktree remove for each
        assert worktree_mocks.run.call_count >= 3

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_cleanup_all_with_failures(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Test cleanup continues even if some removals fail."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        for num in (123, 456):
            path = manager.base_dir / f"issue-{num}"
            path.mkdir(parents=True)
            manager.worktrees[num] = path

        # First removal fails, second succeeds
        worktree_mocks.run.side_effect = [
            subprocess.CalledProcessError(1, "git"),
            Mock(),
        ]

        # Should not crash
        manager.cleanup_all()

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_remove_worktree_missing_dir_is_idempotent(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Removing a worktree whose directory is already gone succeeds (#1532).

        Regression for the `[Errno 2] No such file or directory` failures: a
        missing directory must be treated as already-removed (drop the key,
        prune metadata) rather than running `git worktree remove` on a gone dir.
        """
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        # Registered but never created on disk (the post-first-removal alias case).
        gone_path = manager.base_dir / "issue-28"
        manager.worktrees[28] = gone_path

        manager.remove_worktree(28)

        assert 28 not in manager.worktrees
        # No `git worktree remove` fired; only the metadata prune.
        assert all(
            call.args[0][0:3] != ["git", "worktree", "remove"]
            for call in worktree_mocks.run.call_args_list
        )
        assert any(
            call.args[0] == ["git", "worktree", "prune"]
            for call in worktree_mocks.run.call_args_list
        )

    @patch("hephaestus.git.worktree_manager.is_clean_working_tree", return_value=True)
    def test_cleanup_all_dedups_aliased_paths(
        self, mock_clean: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Several issue keys aliasing one path remove it once, no errors (#1532).

        Reproduces the branch-reuse aliasing (issues #12/#29/#65 sharing the
        issue-28 worktree): the shared directory is removed exactly once and the
        aliased registrations are dropped without re-running removal on a gone dir.
        """
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        shared = manager.base_dir / "issue-28"
        shared.mkdir(parents=True)
        # 28 owns the dir; 12/29/65 alias the same path (branch-reuse).
        for num in (28, 12, 29, 65):
            manager.worktrees[num] = shared

        manager.cleanup_all()

        assert manager.worktrees == {}
        assert manager.preserved == []
        # `git worktree remove` runs exactly once for the shared directory.
        remove_calls = [
            call
            for call in worktree_mocks.run.call_args_list
            if call.args[0][0:3] == ["git", "worktree", "remove"]
        ]
        assert len(remove_calls) == 1

    def test_prune_worktrees(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test pruning stale worktree metadata."""
        worktree_mocks.repo_root.return_value = tmp_path
        # Mock base branch auto-detection
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        manager.prune_worktrees()

        # Detection is lazy: only the prune call should fire here.
        assert worktree_mocks.run.call_count == 1
        call_args = worktree_mocks.run.call_args[0][0]
        assert call_args == ["git", "worktree", "prune"]

    def test_list_worktrees(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test listing all worktrees."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        mock_result = Mock()
        mock_result.stdout = (
            "worktree /repo\0"
            "HEAD abc123\0"
            "branch refs/heads/main\0\0"
            "worktree /repo/build/.worktrees/issue\n123\0"
            "HEAD def456\0"
            "branch refs/heads/123-feature\0\0"
        )
        worktree_mocks.run.return_value = mock_result

        worktrees = manager.list_worktrees()

        assert len(worktrees) == 2
        assert worktrees[0]["path"] == "/repo"
        assert worktrees[0]["commit"] == "abc123"
        assert worktrees[0]["branch"] == "refs/heads/main"
        assert worktrees[1]["path"] == "/repo/build/.worktrees/issue\n123"
        assert worktrees[1]["commit"] == "def456"
        assert worktrees[1]["branch"] == "refs/heads/123-feature"
        assert worktree_mocks.run.call_args.args[0] == [
            "git",
            "worktree",
            "list",
            "--porcelain",
            "-z",
        ]

    def test_list_worktrees_fallback_for_git_older_than_2_36(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Verify the old-host plain-porcelain fallback and its cached decision."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        assert manager._worktree_list_z_supported is None

        plain_output = (
            "worktree /repo\n"
            "HEAD link gitdir:core.worktree\n"
            "bare\n"
            "\n"
            "worktree /repo/build/.worktrees/issue-123\n"
            "HEAD a1b2c3d4e5f60718293a4b5c6d7e8f9012345678\n"
            "branch refs/heads/123-feature\n"
            "locked\n"
            "\n"
        )
        plain_result = Mock()
        plain_result.stdout = plain_output
        issued: list[list[str]] = []

        def fake_run(cmd: list[str], **_: Any) -> Mock:
            issued.append(cmd)
            if cmd[-1] == "-z":
                raise subprocess.CalledProcessError(129, cmd)
            return plain_result

        worktree_mocks.run.side_effect = fake_run

        worktrees = manager.list_worktrees()

        assert manager._worktree_list_z_supported is False
        assert len(worktrees) == 2
        assert worktrees[0]["path"] == "/repo"
        assert "branch" not in worktrees[0]
        assert worktrees[0]["commit"] == "link gitdir:core.worktree"
        assert worktrees[1]["path"] == "/repo/build/.worktrees/issue-123"
        assert worktrees[1]["branch"] == "refs/heads/123-feature"
        assert worktrees[1]["commit"] == "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        # From now on the plain form runs without re-probing ``-z``.
        assert manager.list_worktrees() == worktrees
        assert len(issued) == 3
        assert issued[0] == ["git", "worktree", "list", "--porcelain", "-z"]
        assert all(cmd == ["git", "worktree", "list", "--porcelain"] for cmd in issued[1:])

    def test_legacy_worktree_list_probe_emits_no_error(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The expected unsupported-flag probe stays quiet while fallback works."""
        manager = WorktreeManager(base_dir=tmp_path / "base", repo_root=tmp_path)
        assert manager._worktree_list_z_supported is None
        plain_output = "worktree /repo\nHEAD abc123\nbranch refs/heads/main\n\n"
        issued: list[list[str]] = []

        def fake_shared_run_git(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            issued.append(cmd)
            if cmd[-1] == "-z":
                raise subprocess.CalledProcessError(129, cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=plain_output, stderr="")

        with (
            caplog.at_level(logging.ERROR),
            patch(
                "hephaestus.git.runtime._shared_run_git",
                side_effect=fake_shared_run_git,
            ),
        ):
            worktrees = manager.list_worktrees()
            assert manager.list_worktrees() == worktrees

        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert manager._worktree_list_z_supported is False
        assert worktrees == [{"path": "/repo", "commit": "abc123", "branch": "refs/heads/main"}]
        assert issued == [
            ["git", "worktree", "list", "--porcelain", "-z"],
            ["git", "worktree", "list", "--porcelain"],
            ["git", "worktree", "list", "--porcelain"],
        ]

    @pytest.mark.parametrize("raise_on_error", [False, True], ids=["return-empty", "raise"])
    def test_list_worktrees_non_129_failure_does_not_fall_back(
        self,
        worktree_mocks: Any,
        tmp_path: Any,
        raise_on_error: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Only an unsupported ``-z`` flag selects plain porcelain."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        command = ["git", "worktree", "list", "--porcelain", "-z"]
        error = subprocess.CalledProcessError(
            1,
            command,
            output="partial worktree output\n",
            stderr="fatal: listing failed\n",
        )
        result = Mock()
        result.stdout = "worktree /repo\0HEAD abc123\0branch refs/heads/main\0\0"
        worktree_mocks.run.side_effect = [error, result]

        with caplog.at_level(logging.ERROR):
            if raise_on_error:
                with pytest.raises(RuntimeError, match="Failed to list git worktrees") as captured:
                    manager.list_worktrees(raise_on_error=True)
                assert captured.value.__cause__ is error
            else:
                assert manager.list_worktrees() == []

        assert any(record.levelno >= logging.ERROR for record in caplog.records)
        assert "Subprocess failed with exit code 1" in caplog.text
        assert str(tmp_path) in caplog.text
        assert "partial worktree output" in caplog.text
        assert "fatal: listing failed" in caplog.text
        worktree_mocks.run.assert_called_once()
        assert manager._worktree_list_z_supported is None
        assert manager.list_worktrees() == [
            {"path": "/repo", "commit": "abc123", "branch": "refs/heads/main"}
        ]
        assert manager._worktree_list_z_supported is True
        assert [call.args[0] for call in worktree_mocks.run.call_args_list] == [command, command]

    def test_list_worktrees_cached_z_failure_raises(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A cached ``-z`` decision is never probed again."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        manager._worktree_list_z_supported = True
        worktree_mocks.run.side_effect = [
            subprocess.CalledProcessError(129, ["git", "worktree", "list", "--porcelain", "-z"]),
            subprocess.CalledProcessError(1, ["git", "worktree", "list", "--porcelain"]),
        ]

        with pytest.raises(RuntimeError, match="Failed to list git worktrees"):
            manager.list_worktrees(raise_on_error=True)

    def test_list_worktrees_cached_z_failure_logs_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A cached ``-z`` failure emits one ERROR record."""
        manager = WorktreeManager(base_dir=tmp_path / "base", repo_root=tmp_path)
        manager._worktree_list_z_supported = True
        command = ["git", "worktree", "list", "--porcelain", "-z"]
        failure = subprocess.CalledProcessError(129, command, stderr="fatal: cached failure\n")

        with (
            caplog.at_level(logging.ERROR),
            patch("hephaestus.git.runtime._shared_run_git", side_effect=failure) as mock_run,
            pytest.raises(RuntimeError, match="Failed to list git worktrees"),
        ):
            manager.list_worktrees(raise_on_error=True)

        mock_run.assert_called_once()
        errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "Subprocess failed with exit code 129" in errors[0].getMessage()
        assert "fatal: cached failure" in errors[0].getMessage()

    def test_list_worktrees_timeout_is_not_a_fallback_signal(
        self,
        worktree_mocks: Any,
        tmp_path: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A timeout on the old hosts still propagates, not a plain retry."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_mocks.run.side_effect = subprocess.TimeoutExpired(
            "git worktree list --porcelain -z", timeout=5
        )

        with caplog.at_level(logging.ERROR), pytest.raises(subprocess.TimeoutExpired):
            manager.list_worktrees()

        assert any(record.levelno >= logging.ERROR for record in caplog.records)
        worktree_mocks.run.assert_called_once()

    def test_list_worktrees_all_forms_fail(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Both plain and ``-z`` failing yields [] or a RuntimeError."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_mocks.run.side_effect = subprocess.CalledProcessError(
            129, ["git", "worktree", "list"]
        )

        assert manager.list_worktrees() == []
        assert worktree_mocks.run.call_count == 2

        with pytest.raises(RuntimeError, match="Failed to list git worktrees"):
            manager.list_worktrees(raise_on_error=True)

    def test_ensure_branch_deleted(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """Test deleting branch from local and remote."""
        worktree_mocks.repo_root.return_value = tmp_path
        # Mock base branch auto-detection
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        manager.ensure_branch_deleted("feature-branch")

        # Detection is lazy: only local delete + remote delete fire.
        assert worktree_mocks.run.call_count == 2
        # Check local delete (first call now)
        local_call = worktree_mocks.run.call_args_list[0][0][0]
        assert "branch" in local_call and "-D" in local_call
        # Check remote delete (second call now)
        remote_call = worktree_mocks.run.call_args_list[1][0][0]
        assert "push" in remote_call and "--delete" in remote_call

    def test_ensure_branch_deleted_handles_failure(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Test branch deletion handles failures gracefully."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()

        # Both deletes fail but shouldn't crash
        worktree_mocks.run.side_effect = subprocess.CalledProcessError(1, "git")

        # Should not raise
        manager.ensure_branch_deleted("feature-branch")


# ---------------------------------------------------------------------------
# #382/A4-05: base_branch silently defaulting to non-existent origin/main
# ---------------------------------------------------------------------------


class TestBaseBranchDetectionRaisesOnFailure:
    """Tests that WorktreeManager raises RuntimeError when base branch can't be detected.

    Detection is lazy: construction succeeds, the error fires on first
    ``base_branch`` access (or on the first ``create_worktree`` call, which
    reads the property).
    """

    @patch("hephaestus.git.worktree_manager.get_repo_root")
    def test_raises_when_no_candidates_exist(self, mock_get_root: Any, tmp_path: Any) -> None:
        """If symbolic-ref fails and neither origin/main nor origin/master exist, raise."""
        mock_get_root.return_value = tmp_path

        # All git calls fail: symbolic-ref, origin/main verify, origin/master verify
        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=subprocess.CalledProcessError(128, "git"),
        ):
            mgr = WorktreeManager()
            with pytest.raises(RuntimeError, match="Could not auto-detect the remote base branch"):
                _ = mgr.base_branch

    @patch("hephaestus.git.worktree_manager.get_repo_root")
    def test_no_longer_silently_defaults_to_origin_main(
        self, mock_get_root: Any, tmp_path: Any
    ) -> None:
        """Verify the old silent default (origin/main) is gone — raises instead."""
        mock_get_root.return_value = tmp_path

        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=subprocess.CalledProcessError(128, "git"),
        ):
            mgr = WorktreeManager()
            with pytest.raises(RuntimeError):
                _ = mgr.base_branch

    @patch("hephaestus.git.worktree_manager.get_repo_root")
    def test_explicit_base_branch_bypasses_detection(
        self, mock_get_root: Any, tmp_path: Any
    ) -> None:
        """Passing base_branch= explicitly skips auto-detection entirely."""
        mock_get_root.return_value = tmp_path

        # Even if git fails, passing base_branch= explicitly must succeed
        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=subprocess.CalledProcessError(128, "git"),
        ):
            mgr = WorktreeManager(base_branch="origin/custom")

        assert mgr.base_branch == "origin/custom"

    @patch("hephaestus.git.worktree_manager.get_repo_root")
    def test_loop_trunk_githash_bypasses_remote_detection(
        self, mock_get_root: Any, tmp_path: Any
    ) -> None:
        """Loop phases build issue worktrees from the exact validated trunk commit."""
        mock_get_root.return_value = tmp_path

        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=AssertionError("remote detection should not run"),
        ):
            mgr = WorktreeManager(trunk_githash="330a7b1")

        assert mgr.base_branch == "330a7b1"

    @patch("hephaestus.git.worktree_manager.get_repo_root")
    def test_explicit_base_branch_overrides_loop_trunk_githash(
        self, mock_get_root: Any, tmp_path: Any
    ) -> None:
        """Manual callers can still force a specific base branch."""
        mock_get_root.return_value = tmp_path

        with patch.dict("os.environ", {"HEPH_TRUNK_GITHASH": "330a7b1"}):
            mgr = WorktreeManager(base_branch="origin/custom")

        assert mgr.base_branch == "origin/custom"

    @patch("hephaestus.git.worktree_manager.get_repo_root")
    def test_construction_succeeds_when_detection_would_fail(
        self, mock_get_root: Any, tmp_path: Any
    ) -> None:
        """Constructing the manager must NOT eagerly detect the base branch.

        This guards against regressions where eager detection makes
        WorktreeManager unusable in test fixtures or other environments
        without origin/* refs.
        """
        mock_get_root.return_value = tmp_path

        with patch(
            "hephaestus.git.worktree_manager.run",
            side_effect=subprocess.CalledProcessError(128, "git"),
        ):
            # Should not raise — detection is deferred
            mgr = WorktreeManager()

        assert mgr.repo_root == tmp_path


@pytest.mark.usefixtures("require_git_path_format")
class TestCreateWorktreeBranchCollision:
    """create_worktree protects writer worktrees from cross-issue collisions."""

    def test_different_issue_cannot_reuse_branch_worktree(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        existing = manager.base_dir / "issue-708"

        # The branch 708-auto-impl is already checked out in the issue-708 worktree.
        with patch.object(
            manager,
            "list_worktrees",
            return_value=[
                {"path": str(existing), "branch": "refs/heads/708-auto-impl", "commit": "abc"},
            ],
        ):
            with pytest.raises(BranchWorktreeOwnedError) as raised:
                manager.create_worktree(725, "708-auto-impl")

        assert raised.value.branch == "708-auto-impl"
        assert raised.value.owner_path == existing
        assert 725 not in manager.worktrees

    def test_same_issue_reuses_branch_worktree(self, worktree_mocks: Any, tmp_path: Any) -> None:
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        existing = manager.base_dir / "issue-708"

        with patch.object(
            manager,
            "list_worktrees",
            return_value=[
                {"path": str(existing), "branch": "refs/heads/708-auto-impl", "commit": "abc"},
            ],
        ):
            assert manager.create_worktree(708, "708-auto-impl") == existing
        assert manager.worktrees[708] == existing

    def test_same_issue_reuses_absolute_holder_with_a_relative_base_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Git's absolute worktree path matches a relative manager configuration."""
        repo_root = tmp_path / "repo"
        (repo_root / ".git").mkdir(parents=True)
        monkeypatch.chdir(tmp_path)
        manager = WorktreeManager(repo_root=Path("repo"), base_dir=Path("repo/build/.worktrees"))
        existing = (repo_root / "build" / ".worktrees" / "issue-708").resolve()

        with patch.object(
            manager,
            "list_worktrees",
            return_value=[
                {"path": str(existing), "branch": "refs/heads/708-auto-impl", "commit": "abc"},
            ],
        ):
            assert manager.create_worktree(708, "708-auto-impl") == existing

        assert manager.worktrees[708] == existing

    def test_isolated_checkout_does_not_reuse_branch_holder(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """An isolated reviewer gets an in-root detached checkout (#2276)."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()
        external_writer = tmp_path.parent / "writer-worktree"
        implementation_writer = manager.base_dir / "issue-725"
        implementation_writer.mkdir()
        (implementation_writer / "pending-change").write_text("preserve me")

        with patch.object(
            manager,
            "list_worktrees",
            return_value=[
                {
                    "path": str(external_writer),
                    "branch": "refs/heads/708-auto-impl",
                    "commit": "abc",
                }
            ],
        ):
            result = manager.create_worktree(725, "708-auto-impl", isolated=True)

        assert result == manager.base_dir / "review-pr-725"
        assert result != external_writer
        assert result != implementation_writer
        assert manager.worktrees["review-pr-725"] == result
        assert (implementation_writer / "pending-change").read_text() == "preserve me"
        argvs = [call.args[0] for call in worktree_mocks.run.call_args_list]
        assert ["git", "worktree", "add", "--detach", str(result), "708-auto-impl"] in argvs

    def test_no_reuse_when_branch_not_checked_out_elsewhere(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """When the branch is NOT in any worktree, normal add path runs."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        with patch.object(manager, "list_worktrees", return_value=[]):
            result = manager.create_worktree(123, "123-auto-impl")

        assert result == manager.base_dir / "issue-123"
        add_calls = [
            c
            for c in worktree_mocks.run.call_args_list
            if c[0] and c[0][0][:3] == ["git", "worktree", "add"]
        ]
        assert len(add_calls) == 1, "fresh branch must add exactly one worktree"

    def test_branch_lookup_failure_aborts_before_worktree_add(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """If branch ownership cannot be listed, fail closed before adding."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()

        with patch.object(manager, "list_worktrees", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="Cannot safely determine"):
                manager.create_worktree(725, "708-auto-impl")

        add_calls = [
            c
            for c in worktree_mocks.run.call_args_list
            if c[0] and c[0][0][:3] == ["git", "worktree", "add"]
        ]
        assert add_calls == []

    def test_stale_local_branch_without_unique_commits_fast_forwards_to_base(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A stale local issue branch should not make the implementer rework old code."""
        worktree_mocks.repo_root.return_value = tmp_path

        def fake_run(argv: list[str], **_: Any) -> MagicMock:
            if argv[:3] == ["git", "rev-parse", "--verify"]:
                return MagicMock(stdout="oldsha\n", returncode=0)
            if argv[:3] == ["git", "rev-list", "--left-right"]:
                return MagicMock(stdout="7 0\n", returncode=0)
            if argv[:2] == ["git", "symbolic-ref"]:
                return MagicMock(stdout="origin/main\n", returncode=0)
            return MagicMock(stdout="", returncode=0)

        worktree_mocks.run.side_effect = fake_run
        manager = WorktreeManager()

        with patch.object(manager, "list_worktrees", return_value=[]):
            manager.create_worktree(1109, "1109-auto-impl")

        argvs = [c.args[0] for c in worktree_mocks.run.call_args_list]
        add_argv = [
            "git",
            "worktree",
            "add",
            str(manager.base_dir / "issue-1109"),
            "1109-auto-impl",
        ]
        assert ["git", "branch", "-f", "1109-auto-impl", manager.base_branch] in argvs
        assert add_argv in argvs

    def test_started_lane_does_not_fast_forward_a_stale_local_branch(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A started lane resumes its exact head even when origin advanced."""
        worktree_mocks.repo_root.return_value = tmp_path

        def fake_run(argv: list[str], **_: Any) -> MagicMock:
            if argv[:3] == ["git", "rev-parse", "--verify"]:
                return MagicMock(stdout="oldsha\n", returncode=0)
            if argv[:3] == ["git", "rev-list", "--left-right"]:
                return MagicMock(stdout="7 0\n", returncode=0)
            if argv[:2] == ["git", "symbolic-ref"]:
                return MagicMock(stdout="origin/main\n", returncode=0)
            return MagicMock(stdout="", returncode=0)

        worktree_mocks.run.side_effect = fake_run
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1109"

        manager._add_worktree_for_branch(
            worktree_path,
            "1109-auto-impl",
            preserve_started_lane=True,
            timeout=60,
        )

        argvs = [c.args[0] for c in worktree_mocks.run.call_args_list]
        assert ["git", "branch", "-f", "1109-auto-impl", manager.base_branch] not in argvs
        assert [
            "git",
            "worktree",
            "add",
            str(worktree_path),
            "1109-auto-impl",
        ] in argvs

    def test_started_lane_does_not_delete_a_branch_without_unique_commits(
        self, worktree_mocks: Any, tmp_path: Path
    ) -> None:
        """Base-relative cleanup is disabled after implementation starts."""
        worktree_mocks.repo_root.return_value = tmp_path

        def fake_run(argv: list[str], **_: Any) -> MagicMock:
            if argv[:3] == ["git", "rev-list", "--count"]:
                return MagicMock(stdout="0\n", returncode=0)
            if argv[:2] == ["git", "symbolic-ref"]:
                return MagicMock(stdout="origin/main\n", returncode=0)
            return MagicMock(stdout="oldsha\n", returncode=0)

        worktree_mocks.run.side_effect = fake_run
        manager = WorktreeManager()
        lane = manager.base_dir / "issue-1109"

        with (
            patch.object(manager, "_registered_worktree_paths", return_value=set()),
            patch.object(manager, "list_worktrees", return_value=[]),
        ):
            manager._assert_implementation_writer_is_controlled(
                issue_number=1109,
                branch_name="1109-auto-impl",
                worktree_path=lane,
                reserved_remote_branch_sha=None,
                implementation_writer_handoff=None,
                timeout=60,
                preserve_started_lane=True,
            )

        argvs = [c.args[0] for c in worktree_mocks.run.call_args_list]
        assert ["git", "branch", "-D", "1109-auto-impl"] not in argvs

    @pytest.mark.parametrize(
        "condition",
        ["dirty", "detached", "wrong_branch", "head_changed", "holder_changed"],
    )
    def test_preserve_started_lane_rejects_unusable_registered_lane(
        self, tmp_path: Path, condition: str
    ) -> None:
        """A dirty, detached, moved, or drifting registered lane fails closed."""
        issue_number = 7
        expected_reason = {
            "dirty": "implementation writer started lane is dirty",
            "detached": "implementation writer started lane is detached",
            "wrong_branch": "implementation writer started lane is on a different branch",
            "head_changed": "implementation writer started lane changed during reuse",
            "holder_changed": "implementation writer predecessor holder changed",
        }
        with _registered_started_writer_lane(tmp_path, issue_number) as (
            manager,
            repo,
            lane,
            branch,
        ):
            source_manager = SourceWorkspaceManager(repo, repository="test/repo")
            expected_after: dict[str, object] = {}

            def lane_state() -> dict[str, object]:
                branch_result = subprocess.run(
                    ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                    cwd=lane,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                listed = _run_git(repo, "worktree", "list", "--porcelain")
                listed_paths = {
                    Path(line.removeprefix("worktree ")).resolve()
                    for line in listed.splitlines()
                    if line.startswith("worktree ")
                }
                return {
                    "registered": lane.resolve() in listed_paths,
                    "head": _run_git(lane, "rev-parse", "HEAD"),
                    "branch": branch_result.stdout.strip()
                    if branch_result.returncode == 0
                    else None,
                    "status": _run_git(lane, "status", "--porcelain"),
                    "content": (lane / "tracked.txt").read_text(encoding="utf-8"),
                }

            holder_patch: Any = nullcontext()
            if condition == "dirty":
                (lane / "tracked.txt").write_text("dirty\n", encoding="utf-8")
            elif condition == "detached":
                _run_git(lane, "checkout", "-q", "--detach")
            elif condition == "wrong_branch":
                _run_git(lane, "checkout", "-q", "-b", f"{issue_number}-other")
            elif condition == "head_changed":
                original_holder_state = manager._assert_writer_transition_holder_state

                def advance_head(**kwargs: Any) -> None:
                    (lane / "tracked.txt").write_text("advanced\n", encoding="utf-8")
                    _run_git(lane, "commit", "-q", "--no-gpg-sign", "-am", "external")
                    expected_after.update(lane_state())
                    original_holder_state(**kwargs)

                holder_patch = patch.object(
                    manager,
                    "_assert_writer_transition_holder_state",
                    side_effect=advance_head,
                )
            elif condition == "holder_changed":
                real_list_worktrees = manager.list_worktrees
                calls = 0

                def drifting_list_worktrees(*args: Any, **kwargs: Any) -> list[dict[str, str]]:
                    nonlocal calls
                    records = real_list_worktrees(*args, **kwargs)
                    calls += 1
                    if calls >= 2:
                        records = [
                            *records,
                            {
                                "path": str(tmp_path / "rogue-holder"),
                                "branch": f"refs/heads/{branch}",
                                "commit": records[0].get("commit", ""),
                            },
                        ]
                    return records

                holder_patch = patch.object(
                    manager, "list_worktrees", side_effect=drifting_list_worktrees
                )
            else:
                raise AssertionError(condition)

            with (
                holder_patch,
                source_manager.implementation_writer_handoff(issue_number) as handoff,
            ):
                before = lane_state()
                with pytest.raises(WorktreeCreationReceiptError) as exc_info:
                    manager.create_worktree(
                        issue_number=issue_number,
                        branch_name=branch,
                        source_lane="impl",
                        implementation_writer_handoff=handoff,
                        preserve_started_lane=True,
                        timeout=60,
                    )
                after = lane_state()

            error = exc_info.value
            assert error.disposition is WorktreeReceiptDisposition.DETERMINISTIC
            assert expected_reason[condition] in str(error)
            assert error.recovery is not None
            assert error.recovery["kind"] == "unproven_predecessor"
            assert error.recovery["item_number"] == issue_number
            assert error.recovery["path"] == str(lane.resolve())
            assert "Inspect it before cleanup" in str(error.recovery["manual_action"])
            expected = expected_after if expected_after else before
            assert after == expected
            assert after["registered"] is True

    def test_preserve_started_lane_rejects_direct_base_pin(self, tmp_path: Path) -> None:
        """A preserve request cannot also pin a direct-scope base SHA."""
        issue_number = 7
        with _registered_started_writer_lane(tmp_path, issue_number) as (
            manager,
            repo,
            lane,
            branch,
        ):
            head = _run_git(lane, "rev-parse", "HEAD")
            before = (
                head,
                _run_git(lane, "branch", "--show-current"),
                _run_git(lane, "status", "--porcelain"),
                (lane / "tracked.txt").read_text(encoding="utf-8"),
            )
            source_manager = SourceWorkspaceManager(repo, repository="test/repo")
            with (
                source_manager.implementation_writer_handoff(issue_number) as handoff,
                pytest.raises(RuntimeError, match="preserve_started_lane"),
            ):
                manager.create_worktree(
                    issue_number=issue_number,
                    branch_name=branch,
                    base_sha=head,
                    remote_branch_reserved=True,
                    source_lane="impl",
                    implementation_writer_handoff=handoff,
                    preserve_started_lane=True,
                    timeout=60,
                )

            after = (
                _run_git(lane, "rev-parse", "HEAD"),
                _run_git(lane, "branch", "--show-current"),
                _run_git(lane, "status", "--porcelain"),
                (lane / "tracked.txt").read_text(encoding="utf-8"),
            )
            assert after == before
            assert lane.exists()

    @pytest.mark.parametrize(
        ("source_lane", "isolated", "implementation_adoption_head"),
        [
            (None, False, None),
            ("review", False, None),
            ("impl", True, None),
            ("impl", False, "a" * 40),
        ],
        ids=["missing-impl-lane", "review-lane", "isolated", "adoption"],
    )
    def test_preserve_started_lane_rejects_out_of_scope_request(
        self,
        tmp_path: Path,
        source_lane: str | None,
        isolated: bool,
        implementation_adoption_head: str | None,
    ) -> None:
        """A preserve request accepts only a non-isolated, non-adopted impl lane."""
        manager = WorktreeManager(
            base_dir=tmp_path / "worktrees",
            base_branch="main",
            repo_root=tmp_path,
        )
        with pytest.raises(RuntimeError, match="preserve_started_lane"):
            manager.create_worktree(
                issue_number=7,
                branch_name="7-auto",
                source_lane=source_lane,
                isolated=isolated,
                implementation_adoption_head=implementation_adoption_head,
                preserve_started_lane=True,
            )

    def test_preserve_started_lane_reuses_unregistered_local_branch(self, tmp_path: Path) -> None:
        """A started lane with a pruned worktree resumes its local branch head.

        The local branch starts at the base. A later base advance must not
        fast-forward this preserved branch.
        """
        issue_number = 7
        repo = tmp_path / "repo"
        repo.mkdir()
        _run_git(repo, "init", "-q", "-b", "main")
        _run_git(repo, "config", "user.name", "Test User")
        _run_git(repo, "config", "user.email", "test@example.invalid")
        (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        _run_git(repo, "add", ".gitignore", "tracked.txt")
        _run_git(repo, "commit", "-q", "--no-gpg-sign", "-m", "base")
        branch = f"{issue_number}-auto"
        _run_git(repo, "branch", branch)
        started_head = _run_git(repo, "rev-parse", branch)
        (repo / "tracked.txt").write_text("advanced\n", encoding="utf-8")
        _run_git(repo, "commit", "-q", "--no-gpg-sign", "-am", "advance base")
        _run_git(
            repo,
            "update-ref",
            "refs/remotes/origin/main",
            _run_git(repo, "rev-parse", "main"),
        )
        manager = WorktreeManager(
            repo_root=repo,
            base_dir=repo / "build" / ".worktrees",
            base_branch="main",
        )
        source_manager = SourceWorkspaceManager(repo, repository="test/repo")
        with source_manager.implementation_writer_handoff(issue_number) as handoff:
            path = manager.create_worktree(
                issue_number=issue_number,
                branch_name=branch,
                source_lane="impl",
                implementation_writer_handoff=handoff,
                preserve_started_lane=True,
                timeout=60,
            )

        assert path == manager.base_dir / f"auto-{issue_number}-impl"
        assert _run_git(path, "rev-parse", "HEAD") == started_head
        assert _run_git(repo, "rev-parse", branch) == started_head
        assert _run_git(path, "branch", "--show-current") == branch
        assert _run_git(path, "status", "--porcelain") == ""

    def test_local_branch_with_unique_commits_is_preserved(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A branch with local work must not be forced back to the base branch."""
        worktree_mocks.repo_root.return_value = tmp_path

        def fake_run(argv: list[str], **_: Any) -> MagicMock:
            if argv[:3] == ["git", "rev-parse", "--verify"]:
                return MagicMock(stdout="localsha\n", returncode=0)
            if argv[:3] == ["git", "rev-list", "--left-right"]:
                return MagicMock(stdout="0 2\n", returncode=0)
            if argv[:2] == ["git", "symbolic-ref"]:
                return MagicMock(stdout="origin/main\n", returncode=0)
            return MagicMock(stdout="", returncode=0)

        worktree_mocks.run.side_effect = fake_run
        manager = WorktreeManager()

        with patch.object(manager, "list_worktrees", return_value=[]):
            manager.create_worktree(1109, "1109-auto-impl")

        argvs = [c.args[0] for c in worktree_mocks.run.call_args_list]
        add_argv = [
            "git",
            "worktree",
            "add",
            str(manager.base_dir / "issue-1109"),
            "1109-auto-impl",
        ]
        assert ["git", "branch", "-f", "1109-auto-impl", "origin/main"] not in argvs
        assert add_argv in argvs

    def test_worktree_holding_branch_matches_full_ref(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """_worktree_holding_branch matches on refs/heads/<name>, returns the path."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()
        p = manager.base_dir / "issue-708"
        with patch.object(
            manager,
            "list_worktrees",
            return_value=[{"path": str(p), "branch": "refs/heads/708-auto-impl", "commit": "x"}],
        ):
            assert manager._worktree_holding_branch("708-auto-impl") == p
            assert manager._worktree_holding_branch("999-auto-impl") is None

    @pytest.mark.parametrize("backend", ["rebase-merge", "rebase-apply"])
    def test_worktree_holding_branch_detects_detached_rebase_owner(
        self, tmp_path: Path, backend: str
    ) -> None:
        """An interrupted detached rebase still owns its original branch."""
        checkout = tmp_path / "checkout"
        linked = tmp_path / "linked"
        subprocess.run(
            ["git", "init", "--initial-branch", "main", str(checkout)],
            check=True,
            capture_output=True,
            text=True,
        )
        for key, value in (
            ("user.name", "Test User"),
            ("user.email", "test@example.com"),
            ("commit.gpgsign", "false"),
        ):
            subprocess.run(
                ["git", "config", key, value],
                cwd=checkout,
                check=True,
                capture_output=True,
                text=True,
            )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "initial"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "topic", str(linked)],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "switch", "--detach"],
            cwd=linked,
            check=True,
            capture_output=True,
            text=True,
        )
        metadata = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", backend],
            cwd=linked,
            check=True,
            capture_output=True,
            text=True,
        )
        rebase_dir = Path(metadata.stdout.strip())
        rebase_dir.mkdir()
        head_name = rebase_dir / "head-name"
        head_name.write_text("refs/heads/topic\n", encoding="utf-8")

        manager = WorktreeManager(
            repo_root=checkout,
            base_dir=tmp_path / "managed-worktrees",
        )

        assert manager._worktree_holding_branch("topic") == linked
        with pytest.raises(BranchWorktreeOwnedError) as raised:
            manager.create_worktree(999, "topic")
        assert raised.value.owner_path == linked
        assert head_name.read_text(encoding="utf-8") == "refs/heads/topic\n"

    @pytest.mark.parametrize("backend", ["rebase-merge", "rebase-apply"])
    def test_worktree_holding_branch_ignores_detached_worktree_without_rebase_metadata(
        self, tmp_path: Path, backend: str
    ) -> None:
        """An ordinary detached worktree does not claim a branch it no longer checks out."""
        checkout = tmp_path / "checkout"
        linked = tmp_path / "linked"
        subprocess.run(["git", "init", "--initial-branch", "main", str(checkout)], check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=checkout, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=checkout, check=True
        )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "initial"], cwd=checkout, check=True
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "topic", str(linked)], cwd=checkout, check=True
        )
        subprocess.run(["git", "switch", "--detach"], cwd=linked, check=True)
        metadata = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", backend],
            cwd=linked,
            check=True,
            capture_output=True,
            text=True,
        )
        Path(metadata.stdout.strip()).mkdir()
        before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=linked, check=True, capture_output=True, text=True
        ).stdout
        manager = WorktreeManager(repo_root=checkout, base_dir=tmp_path / "managed-worktrees")

        assert manager._worktree_holding_branch("topic") is None
        assert (
            subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=linked, check=True, capture_output=True, text=True
            ).stdout
            == before
        )

    @pytest.mark.parametrize("metadata_kind", ["malformed", "symlink"])
    def test_worktree_holding_branch_rejects_hostile_rebase_metadata_without_mutation(
        self, tmp_path: Path, metadata_kind: str
    ) -> None:
        """Malformed rebase metadata fails closed and preserves the detached checkout."""
        checkout = tmp_path / "checkout"
        linked = tmp_path / "linked"
        subprocess.run(["git", "init", "--initial-branch", "main", str(checkout)], check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=checkout, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=checkout, check=True
        )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "initial"], cwd=checkout, check=True
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "topic", str(linked)], cwd=checkout, check=True
        )
        subprocess.run(["git", "switch", "--detach"], cwd=linked, check=True)
        metadata = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "rebase-merge"],
            cwd=linked,
            check=True,
            capture_output=True,
            text=True,
        )
        rebase_dir = Path(metadata.stdout.strip())
        rebase_dir.mkdir()
        head_name = rebase_dir / "head-name"
        if metadata_kind == "malformed":
            head_name.write_text("refs/heads/topic\x01\n", encoding="utf-8")
        else:
            target = tmp_path / "outside-head-name"
            target.write_text("refs/heads/topic\n", encoding="utf-8")
            head_name.symlink_to(target)
        before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=linked, check=True, capture_output=True, text=True
        ).stdout
        manager = WorktreeManager(repo_root=checkout, base_dir=tmp_path / "managed-worktrees")

        with pytest.raises(
            RuntimeError,
            match=r"Rebase branch metadata is invalid|Rebase metadata (path|escapes)",
        ):
            manager._worktree_holding_branch("topic")

        assert (
            subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=linked, check=True, capture_output=True, text=True
            ).stdout
            == before
        )

    def test_refresh_base_branch_refetches_and_redetects(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """refresh_base_branch fetches origin and clears the cached base (#1560)."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()
        # Prime the cache via first access.
        assert manager.base_branch == "origin/main"
        worktree_mocks.run.reset_mock()

        result = manager.refresh_base_branch()

        argvs = [c[0][0] for c in worktree_mocks.run.call_args_list]
        assert ["git", "fetch", "origin"] in argvs, argvs
        assert result == "origin/main"

    def test_refresh_base_branch_fails_closed_when_fetch_fails(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A failed remote refresh does not continue with a stale local ref."""
        worktree_mocks.repo_root.return_value = tmp_path
        fetch_failure = subprocess.CalledProcessError(
            128,
            ["git", "fetch", "origin"],
            stderr="authentication failed",
        )
        worktree_mocks.run.side_effect = [fetch_failure, Mock(stdout="origin/main")]
        manager = WorktreeManager()

        with pytest.raises(RemoteGitRefreshError) as exc_info:
            manager.refresh_base_branch()

        assert exc_info.value.__cause__ is fetch_failure

    def test_refresh_base_branch_noop_when_pinned(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """A pinned base (explicit/HEPH_TRUNK_GITHASH) is never moved by refresh."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager(base_branch="deadbeef")
        worktree_mocks.run.reset_mock()

        result = manager.refresh_base_branch()

        argvs = [c[0][0] for c in worktree_mocks.run.call_args_list]
        assert all(a[:2] != ["git", "fetch"] for a in argvs), argvs
        assert result == "deadbeef"

    def test_create_worktree_refresh_base_fetches(self, worktree_mocks: Any, tmp_path: Any) -> None:
        """create_worktree(refresh_base=True) fetches origin before adding (#1560)."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value.stdout = "origin/main"
        manager = WorktreeManager()
        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            manager.create_worktree(123, "123-feature", refresh_base=True)
        argvs = [c[0][0] for c in worktree_mocks.run.call_args_list]
        assert ["git", "fetch", "origin"] in argvs, argvs

    def test_create_worktree_refresh_base_ignores_loop_trunk_pin(
        self, worktree_mocks: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue-major workers branch from fresh origin/main, not loop-start trunk."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value = Mock(returncode=1, stdout="origin/main")
        manager = WorktreeManager(trunk_githash="3883866")

        with patch.object(manager, "_worktree_holding_branch", return_value=None):
            manager.create_worktree(1420, "1420-auto-impl", refresh_base=True)

        argvs = [c[0][0] for c in worktree_mocks.run.call_args_list]
        assert ["git", "fetch", "origin"] in argvs, argvs
        add_calls = [argv for argv in argvs if argv[:3] == ["git", "worktree", "add"]]
        assert add_calls
        assert add_calls[-1][-1] == "origin/main"

    @patch("hephaestus.git.git_utils.rebase_worktree_onto")
    def test_refresh_base_preserves_existing_local_issue_branch(
        self, mock_rebase: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Worktree creation does not rebase a reused local issue branch."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value = Mock(returncode=0, stdout="origin/main")
        mock_rebase.return_value = True
        manager = WorktreeManager()

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_local_branch_exists", return_value=True),
        ):
            manager.create_worktree(1577, "1577-auto-impl", refresh_base=True)

        mock_rebase.assert_not_called()

    @pytest.mark.parametrize(
        ("local_branch_exists", "remote_branch_exists"),
        [(True, False), (False, True)],
    )
    @patch("hephaestus.git.git_utils.rebase_worktree_onto")
    def test_refresh_base_rebase_conflict_keeps_reused_issue_branch(
        self,
        mock_rebase: Any,
        worktree_mocks: Any,
        tmp_path: Any,
        caplog: pytest.LogCaptureFixture,
        local_branch_exists: bool,
        remote_branch_exists: bool,
    ) -> None:
        """Worktree creation preserves reused branches without a rebase."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value = Mock(returncode=0, stdout="origin/main")
        mock_rebase.return_value = False
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1577"

        with (
            caplog.at_level("WARNING", logger="hephaestus.git.worktree_manager"),
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_local_branch_exists", return_value=local_branch_exists),
            patch.object(manager, "_remote_branch_exists", return_value=remote_branch_exists),
        ):
            result = manager.create_worktree(1577, "1577-auto-impl", refresh_base=True)

        assert result == worktree_path
        assert manager.worktrees[1577] == worktree_path
        mock_rebase.assert_not_called()
        add_calls = [
            call.args[0]
            for call in worktree_mocks.run.call_args_list
            if call.args[0][:3] == ["git", "worktree", "add"]
        ]
        assert add_calls
        if local_branch_exists:
            assert add_calls[-1] == ["git", "worktree", "add", str(worktree_path), "1577-auto-impl"]
        else:
            assert add_calls[-1] == [
                "git",
                "worktree",
                "add",
                "-b",
                "1577-auto-impl",
                str(worktree_path),
                "origin/1577-auto-impl",
            ]
        assert "proceeding with current branch head" not in caplog.text

    @patch("hephaestus.git.git_utils.rebase_worktree_onto")
    def test_refresh_base_preserves_existing_remote_issue_branch(
        self, mock_rebase: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Worktree creation does not rebase a reused remote issue branch."""
        worktree_mocks.repo_root.return_value = tmp_path
        worktree_mocks.run.return_value = Mock(returncode=0, stdout="origin/main")
        mock_rebase.return_value = True
        manager = WorktreeManager()

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_local_branch_exists", return_value=False),
            patch.object(manager, "_remote_branch_exists", return_value=True),
        ):
            manager.create_worktree(1580, "1580-auto-impl", refresh_base=True)

        mock_rebase.assert_not_called()

    def test_create_worktree_removes_partial_worktree_after_add_failure(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Failures after git worktree add must not leak a registered worktree."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1797"

        def fail_after_add(path: Path, *_: Any, **__: Any) -> None:
            path.mkdir(parents=True)
            raise RuntimeError("rebase failed")

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_add_worktree_for_branch", side_effect=fail_after_add),
            pytest.raises(RuntimeError, match="Failed to create worktree"),
        ):
            manager.create_worktree(1797, "1797-auto-impl")

        assert 1797 not in manager.worktrees
        assert not worktree_path.exists()
        argvs = [call.args[0] for call in worktree_mocks.run.call_args_list]
        assert ["git", "worktree", "remove", "--force", str(worktree_path)] in argvs
        assert ["git", "worktree", "prune"] in argvs

    def test_direct_create_failure_releases_unattached_base_branch(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """A failed direct writer setup cannot poison its retry with a base branch."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        branch = "1797-auto-impl-direct-" + "d" * 32
        pin = "a" * 40

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_direct_scope_local_branch_exists", return_value=False),
            patch.object(
                manager, "_add_worktree_for_branch", side_effect=RuntimeError("setup failed")
            ),
            patch.object(manager, "_release_failed_direct_scope_local_branch") as release,
            pytest.raises(RuntimeError, match="Failed to create worktree"),
        ):
            manager.create_worktree(
                1797,
                branch,
                base_sha=pin,
                remote_branch_reserved=True,
                direct_worktree_nonce="d" * 32,
            )

        release.assert_called_once_with(branch, pin, timeout=None)

    def test_create_worktree_prunes_partial_worktree_after_gone_dir_add_failure(
        self, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Failures after git worktree registration prune metadata even if the dir is gone."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1797"

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(
                manager,
                "_add_worktree_for_branch",
                side_effect=RuntimeError("registered worktree vanished"),
            ),
            pytest.raises(RuntimeError, match="Failed to create worktree"),
        ):
            manager.create_worktree(1797, "1797-auto-impl")

        argvs = [call.args[0] for call in worktree_mocks.run.call_args_list]
        assert ["git", "worktree", "remove", "--force", str(worktree_path)] in argvs
        assert ["git", "worktree", "prune"] in argvs

    @patch("hephaestus.git.worktree_manager.shutil.rmtree")
    def test_create_worktree_preserves_add_failure_when_direct_cleanup_fails(
        self, mock_rmtree: Any, worktree_mocks: Any, tmp_path: Any
    ) -> None:
        """Direct removal failures are logged without masking the setup failure."""
        worktree_mocks.repo_root.return_value = tmp_path
        mock_rmtree.side_effect = OSError("busy")
        manager = WorktreeManager()
        worktree_path = manager.base_dir / "issue-1797"

        def fail_after_add(path: Path, *_: Any, **__: Any) -> None:
            path.mkdir(parents=True)
            raise RuntimeError("rebase failed")

        with (
            patch.object(manager, "_worktree_holding_branch", return_value=None),
            patch.object(manager, "_add_worktree_for_branch", side_effect=fail_after_add),
            pytest.raises(RuntimeError, match="Failed to create worktree: rebase failed"),
        ):
            manager.create_worktree(1797, "1797-auto-impl")

        assert worktree_path.exists()
        argvs = [call.args[0] for call in worktree_mocks.run.call_args_list]
        assert ["git", "worktree", "remove", "--force", str(worktree_path)] in argvs
        assert ["git", "worktree", "prune"] in argvs


class TestLocalBranchExists:
    """Tests for diagnostic-preserving local branch lookups."""

    def test_subprocess_failure_is_logged_and_treated_as_absent(
        self,
        worktree_mocks: Any,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Expected subprocess failures stay fail-safe but log diagnostics."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        worktree_mocks.run.side_effect = subprocess.TimeoutExpired(
            ["git", "rev-parse"],
            timeout=5,
        )

        with caplog.at_level(
            "WARNING",
            logger="hephaestus.git.worktree_manager",
        ):
            result = manager._local_branch_exists("2143-auto", timeout=5)

        assert result is False
        assert "Local branch check failed for 2143-auto" in caplog.text
        assert str(tmp_path) in caplog.text
        assert caplog.records[-1].exc_info is not None

    def test_unexpected_runner_error_propagates_unchanged(
        self,
        worktree_mocks: Any,
        tmp_path: Path,
    ) -> None:
        """Unexpected runner errors are re-raised unchanged, not swallowed."""
        worktree_mocks.repo_root.return_value = tmp_path
        manager = WorktreeManager()
        error = RuntimeError("runner contract broken")
        worktree_mocks.run.side_effect = error

        with pytest.raises(RuntimeError, match="runner contract broken") as exc_info:
            manager._local_branch_exists("2143-auto")

        assert exc_info.value is error


def _run_git(cwd: Path, *args: str) -> str:
    """Run one git command in ``cwd`` and return its stripped stdout."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@contextmanager
def _registered_started_writer_lane(
    tmp_path: Path, issue_number: int
) -> Iterator[tuple[WorktreeManager, Path, Path, str]]:
    """Yield a manager, repo, and one real registered writer lane."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q", "-b", "main")
    _run_git(repo, "config", "user.name", "Test User")
    _run_git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _run_git(repo, "add", ".gitignore", "tracked.txt")
    _run_git(repo, "commit", "-q", "--no-gpg-sign", "-m", "base")
    branch = f"{issue_number}-auto"
    lane = repo / "build" / ".worktrees" / f"auto-{issue_number}-impl"
    _run_git(repo, "worktree", "add", "-q", "-b", branch, str(lane))
    manager = WorktreeManager(repo_root=repo, base_dir=lane.parent, base_branch="main")
    yield manager, repo, lane, branch


def _fresh_clone_with_remote_pr_branch(tmp_path: Path, branch: str) -> tuple[Path, str]:
    """Build a clone that has only ``origin/<branch>`` and no local branch.

    The remote keeps the default branch, and a clone checks out only the
    default branch. The remote PR branch stays remote-tracking only, which is
    the state after a fresh intake clone of a repository with an open PR.
    The PR branch has a commit beyond the base so PR-head adoption and base
    fallback have distinct observable results.

    Returns:
        The clone path and the remote PR branch head commit.

    """
    seed = tmp_path / "seed"
    remote = tmp_path / "remote.git"
    seed.mkdir()
    _run_git(seed, "init", "--initial-branch", "main")
    _run_git(seed, "config", "user.name", "Test User")
    _run_git(seed, "config", "user.email", "test@example.com")
    (seed / "tracked.txt").write_text("base\n", encoding="utf-8")
    _run_git(seed, "add", "tracked.txt")
    _run_git(seed, "commit", "-m", "base")
    _run_git(seed, "checkout", "-b", branch)
    (seed / "tracked.txt").write_text("pr head\n", encoding="utf-8")
    _run_git(seed, "add", "tracked.txt")
    _run_git(seed, "commit", "-m", "advance PR head")
    head = _run_git(seed, "rev-parse", branch)
    _run_git(seed, "checkout", "main")
    _run_git(tmp_path, "init", "--bare", str(remote))
    _run_git(seed, "remote", "add", "origin", str(remote))
    _run_git(seed, "push", "origin", "main", branch)
    clone = tmp_path / "clone"
    _run_git(tmp_path, "clone", "--branch", "main", str(remote), str(clone))
    remotes = _run_git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/")
    assert f"refs/remotes/origin/{branch}" in remotes.splitlines()
    heads = _run_git(clone, "for-each-ref", "--format=%(refname)", "refs/heads/")
    assert f"refs/heads/{branch}" not in heads.splitlines()
    return clone, head


class TestFreshCloneReviewAdoption:
    """The read-only review lane adopts a PR branch from a fresh clone."""

    def test_legacy_isolated_review_without_source_lane_uses_base_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Legacy isolated creation keeps its base fallback on a fresh clone."""
        clone, remote_head = _fresh_clone_with_remote_pr_branch(tmp_path, "3822-auto-impl")
        base_head = _run_git(clone, "rev-parse", "origin/main")
        assert base_head != remote_head
        monkeypatch.setattr(worktree_manager_module, "get_repo_root", lambda: clone)
        manager = WorktreeManager(repo_root=clone)

        created = manager.create_worktree(
            3822,
            "3822-auto-impl",
            isolated=True,
        )

        assert created == manager.base_dir / "review-pr-3822"
        assert _run_git(created, "rev-parse", "HEAD") == base_head

    def test_review_adoption_uses_the_remote_tracking_ref(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A fresh clone without a local branch still gets a review checkout."""
        clone, head = _fresh_clone_with_remote_pr_branch(tmp_path, "3822-auto-impl")
        monkeypatch.setattr(worktree_manager_module, "get_repo_root", lambda: clone)
        manager = WorktreeManager(repo_root=clone)

        with caplog.at_level("INFO", logger="hephaestus.git.worktree_manager"):
            created = manager.create_worktree(
                3822,
                "3822-auto-impl",
                isolated=True,
                source_lane="review",
            )

        assert created == manager.base_dir / "auto-3822-review"
        assert _run_git(created, "rev-parse", "HEAD") == head
        head_ref = subprocess.run(
            ["git", "symbolic-ref", "-q", "HEAD"],
            cwd=created,
            check=False,
            capture_output=True,
            text=True,
        )
        assert head_ref.returncode != 0, "the review checkout must stay detached"
        assert f"Resolved review start ref origin/3822-auto-impl at {head}" in caplog.text
        assert not [record for record in caplog.records if record.levelname == "ERROR"]

    def test_review_adoption_fetches_a_missing_remote_tracking_ref(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A clone that lacks the remote-tracking ref fetches it before the add."""
        clone, head = _fresh_clone_with_remote_pr_branch(tmp_path, "3822-auto-impl")
        _run_git(clone, "update-ref", "-d", "refs/remotes/origin/3822-auto-impl")
        monkeypatch.setattr(worktree_manager_module, "get_repo_root", lambda: clone)
        manager = WorktreeManager(repo_root=clone)

        with caplog.at_level("INFO", logger="hephaestus.git.worktree_manager"):
            created = manager.create_worktree(
                3822,
                "3822-auto-impl",
                isolated=True,
                source_lane="review",
            )

        assert _run_git(created, "rev-parse", "HEAD") == head
        assert f"Resolved review start ref origin/3822-auto-impl at {head}" in caplog.text
        assert not [record for record in caplog.records if record.levelname == "ERROR"]

    def test_review_adoption_fetch_failure_uses_base_without_error_log(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed best-effort fetch falls back to the base without an ERROR."""
        clone, _ = _fresh_clone_with_remote_pr_branch(tmp_path, "3822-auto-impl")
        base_head = _run_git(clone, "rev-parse", "origin/main")
        _run_git(clone, "update-ref", "-d", "refs/remotes/origin/3822-auto-impl")
        _run_git(clone, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))
        monkeypatch.setattr(worktree_manager_module, "get_repo_root", lambda: clone)
        manager = WorktreeManager(repo_root=clone)

        with caplog.at_level("INFO"):
            created = manager.create_worktree(
                3822,
                "3822-auto-impl",
                isolated=True,
                source_lane="review",
            )

        assert _run_git(created, "rev-parse", "HEAD") == base_head
        assert any(
            record.levelname == "WARNING"
            and "Could not fetch origin/3822-auto-impl for the review checkout"
            in record.getMessage()
            for record in caplog.records
        )
        assert not [record for record in caplog.records if record.levelname == "ERROR"]
