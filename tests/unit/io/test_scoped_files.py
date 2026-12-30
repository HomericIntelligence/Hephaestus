"""Tests for owned temporary file and directory scopes."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from hephaestus.io.scoped_files import (
    OwnedFileCleanupError,
    OwnedFileError,
    OwnedFileScope,
)


class _Cancellation(BaseException):
    """Represent cancellation that must still run scope cleanup."""


def test_scope_removes_owned_file_and_directory_on_success(tmp_path: Path) -> None:
    """A successful scope removes only the paths that it created."""
    neighbor = tmp_path / "neighbor.txt"
    neighbor.write_text("keep", encoding="utf-8")

    with OwnedFileScope() as scope:
        scratch = scope.temp_dir(dir=tmp_path, prefix="scratch-")
        prompt = scope.temp_file(dir=tmp_path, prefix="prompt-", suffix=".md")
        with scope.open(prompt, "w", encoding="utf-8") as handle:
            handle.write("private")
        assert stat.S_IMODE(prompt.stat().st_mode) == 0o600
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
        assert prompt.read_text(encoding="utf-8") == "private"

        assert prompt.exists()
        assert scratch.exists()

    assert not prompt.exists()
    assert not scratch.exists()
    assert neighbor.read_text(encoding="utf-8") == "keep"


def test_cleanup_runs_in_reverse_creation_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cleanup removes later files before earlier files and owned directories."""
    events: list[tuple[str, str]] = []
    real_unlink = os.unlink
    real_rmdir = os.rmdir

    def record_unlink(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        events.append(("unlink", Path(os.fspath(path)).name))
        real_unlink(path, *args, **kwargs)

    def record_rmdir(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        events.append(("rmdir", Path(os.fspath(path)).name))
        real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", record_unlink)
    monkeypatch.setattr(os, "rmdir", record_rmdir)

    with OwnedFileScope() as scope:
        root = scope.temp_dir(dir=tmp_path, prefix="scope-")
        (root / "child.txt").write_text("child", encoding="utf-8")
        first = scope.temp_file(dir=tmp_path, prefix="first-")
        second = scope.temp_file(dir=tmp_path, prefix="second-")

    assert events == [
        ("unlink", second.name),
        ("unlink", first.name),
        ("unlink", "child.txt"),
        ("rmdir", root.name),
    ]


@pytest.mark.parametrize("failure_type", [RuntimeError, _Cancellation])
def test_scope_cleans_up_after_base_exception(
    failure_type: type[BaseException],
    tmp_path: Path,
) -> None:
    """Ordinary errors and cancellation both remove created resources."""
    created: list[Path] = []

    with pytest.raises(failure_type):
        with OwnedFileScope() as scope:
            scratch = scope.temp_dir(dir=tmp_path)
            prompt = scope.temp_file(dir=scratch)
            created.extend((scratch, prompt))
            raise failure_type("stop")

    assert all(not path.exists() for path in created)


def test_repeated_close_is_idempotent(tmp_path: Path) -> None:
    """A closed scope does not repeat cleanup or accept new resources."""
    with OwnedFileScope() as scope:
        prompt = scope.temp_file(dir=tmp_path)

    scope.close()
    scope.close()

    assert not prompt.exists()
    with pytest.raises(OwnedFileError, match="closed"):
        scope.temp_file(dir=tmp_path)


def test_publish_disarms_only_the_source(tmp_path: Path) -> None:
    """Publishing moves the temporary file and leaves the destination retained."""
    destination = tmp_path / "result.txt"

    with OwnedFileScope() as scope:
        prompt = scope.temp_file(dir=tmp_path, prefix="prompt-")
        with scope.open(prompt, "w", encoding="utf-8") as handle:
            handle.write("published")
        published = scope.publish(prompt, destination)

    assert published == destination
    assert destination.read_text(encoding="utf-8") == "published"
    assert not prompt.exists()


def test_publish_failure_keeps_destination_and_cleans_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failed rename does not change the destination and removes the source."""
    destination = tmp_path / "result.txt"
    destination.write_text("original", encoding="utf-8")
    source: Path | None = None

    def fail_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        with OwnedFileScope() as scope:
            source = scope.temp_file(dir=tmp_path)
            with scope.open(source, "w", encoding="utf-8") as handle:
                handle.write("replacement")
            scope.publish(source, destination)

    assert source is not None
    assert destination.read_text(encoding="utf-8") == "original"
    assert not source.exists()


def test_publish_uncertain_rename_keeps_destination(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An uncertain rename outcome cannot cause destination deletion."""
    destination = tmp_path / "result.txt"
    real_replace = os.replace

    def rename_then_fail(
        source: object,
        target: object,
        **kwargs: object,
    ) -> None:
        real_replace(source, target, **kwargs)  # type: ignore[arg-type]
        raise OSError("rename outcome unknown")

    monkeypatch.setattr(os, "replace", rename_then_fail)
    source: Path | None = None
    with pytest.raises(OSError, match="rename outcome unknown"):
        with OwnedFileScope() as scope:
            source = scope.temp_file(dir=tmp_path)
            with scope.open(source, "w", encoding="utf-8") as handle:
                handle.write("published")
            scope.publish(source, destination)

    assert source is not None
    assert destination.read_text(encoding="utf-8") == "published"
    assert not source.exists()


def test_publish_rejects_replaced_source_and_preserves_it(tmp_path: Path) -> None:
    """A replaced source is not published or removed."""
    destination = tmp_path / "result.txt"
    foreign = tmp_path / "foreign.txt"
    foreign.write_text("foreign", encoding="utf-8")
    replacement: Path | None = None

    with pytest.raises(OwnedFileError, match="symbolic link"):
        with OwnedFileScope() as scope:
            replacement = scope.temp_file(dir=tmp_path)
            replacement.unlink()
            replacement.symlink_to(foreign)
            scope.publish(replacement, destination)

    assert replacement is not None
    assert replacement.is_symlink()
    assert foreign.read_text(encoding="utf-8") == "foreign"
    assert not destination.exists()


def test_retain_preserves_file_and_directory(tmp_path: Path) -> None:
    """Explicit retention hands off created paths without cleanup."""
    with OwnedFileScope() as scope:
        artifact = scope.temp_file(dir=tmp_path, prefix="artifact-")
        with scope.open(artifact, "w", encoding="utf-8") as handle:
            handle.write("keep")
        directory = scope.temp_dir(dir=tmp_path, prefix="retained-")
        (directory / "child.txt").write_text("keep", encoding="utf-8")
        scope.retain(artifact)
        scope.retain(directory)

    assert artifact.read_text(encoding="utf-8") == "keep"
    assert (directory / "child.txt").read_text(encoding="utf-8") == "keep"


def test_cleanup_preserves_shared_parent_directory(tmp_path: Path) -> None:
    """Cleanup removes only the created file from a shared directory."""
    shared = tmp_path / "shared"
    shared.mkdir()
    sibling = shared / "sibling.txt"
    sibling.write_text("keep", encoding="utf-8")

    with OwnedFileScope() as scope:
        created = scope.temp_file(dir=shared)

    assert shared.is_dir()
    assert sibling.read_text(encoding="utf-8") == "keep"
    assert not created.exists()


def test_chmod_applies_final_permissions_after_write(tmp_path: Path) -> None:
    """Final permissions are set after content is written and survive publish."""
    destination = tmp_path / "result.txt"
    with OwnedFileScope() as scope:
        source = scope.temp_file(dir=tmp_path, prefix="secret-")
        with scope.open(source, "w", encoding="utf-8") as handle:
            handle.write("immutable")
        scope.chmod(source, 0o400)
        assert stat.S_IMODE(source.stat().st_mode) == 0o400
        published = scope.publish(source, destination)

    assert published == destination
    assert destination.read_text(encoding="utf-8") == "immutable"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400


def test_chmod_rejects_replaced_file_without_changing_foreign_file(tmp_path: Path) -> None:
    """Changing permissions never applies to a replacement file."""
    path: Path | None = None
    with pytest.raises(OwnedFileError, match="identity"):
        with OwnedFileScope() as scope:
            path = scope.temp_file(dir=tmp_path)
            path.unlink()
            path.write_text("foreign", encoding="utf-8")
            path.chmod(0o644)
            scope.chmod(path, 0o600)

    assert path is not None
    assert path.read_text(encoding="utf-8") == "foreign"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_scope_rejects_preexisting_paths(tmp_path: Path) -> None:
    """A scope cannot accept an arbitrary pre-existing path for cleanup."""
    existing = tmp_path / "existing.txt"
    existing.write_text("keep", encoding="utf-8")

    with OwnedFileScope() as scope:
        with pytest.raises(OwnedFileError, match="not owned"):
            scope.retain(existing)
        with pytest.raises(OwnedFileError, match="not owned"):
            scope.publish(existing, tmp_path / "result.txt")

    assert existing.read_text(encoding="utf-8") == "keep"


def test_independent_scopes_do_not_share_resources(tmp_path: Path) -> None:
    """One scope cannot publish or remove another scope's resources."""
    first = OwnedFileScope()
    second = OwnedFileScope()
    first.__enter__()
    second.__enter__()
    try:
        first_file = first.temp_file(dir=tmp_path, prefix="first-")
        second_file = second.temp_file(dir=tmp_path, prefix="second-")
        with pytest.raises(OwnedFileError, match="not owned"):
            second.publish(first_file, tmp_path / "result.txt")
        first.close()
        assert not first_file.exists()
        assert second_file.exists()
    finally:
        first.close()
        second.close()

    assert not second_file.exists()


@pytest.mark.parametrize(
    "replacement",
    ["file", "symlink", "hard-link", "foreign-directory"],
)
def test_cleanup_preserves_replaced_resources(
    replacement: str,
    tmp_path: Path,
) -> None:
    """Cleanup preserves paths whose identity or ownership changed."""
    target = tmp_path / "target.txt"
    target.write_text("foreign", encoding="utf-8")
    changed: Path | None = None
    extra: Path | None = None

    with pytest.raises(OwnedFileCleanupError) as exc_info:
        with OwnedFileScope() as scope:
            if replacement == "foreign-directory":
                changed = scope.temp_dir(dir=tmp_path, prefix="changed-")
                changed.rmdir()
                changed.mkdir()
                (changed / "foreign.txt").write_text("foreign", encoding="utf-8")
            else:
                changed = scope.temp_file(dir=tmp_path, prefix="changed-")
                if replacement == "file":
                    changed.unlink()
                    changed.write_text("foreign", encoding="utf-8")
                elif replacement == "symlink":
                    changed.unlink()
                    changed.symlink_to(target)
                else:
                    extra = tmp_path / "hard-link.txt"
                    os.link(changed, extra)

    assert changed is not None
    assert changed.exists()
    assert any(item.path == changed for item in exc_info.value.retained)
    if replacement == "foreign-directory":
        assert (changed / "foreign.txt").read_text(encoding="utf-8") == "foreign"
    elif replacement == "symlink":
        assert changed.is_symlink()
        assert target.read_text(encoding="utf-8") == "foreign"
    elif replacement == "hard-link":
        assert extra is not None and extra.exists()
    else:
        assert changed.read_text(encoding="utf-8") == "foreign"


def test_cleanup_preserves_directory_with_replaced_owned_child(tmp_path: Path) -> None:
    """A changed tracked child keeps its owned parent directory in place."""
    root: Path | None = None
    child: Path | None = None

    with pytest.raises(OwnedFileCleanupError) as exc_info:
        with OwnedFileScope() as scope:
            root = scope.temp_dir(dir=tmp_path)
            child = scope.temp_file(dir=root)
            child.unlink()
            child.write_text("foreign", encoding="utf-8")

    assert root is not None and root.exists()
    assert child is not None and child.read_text(encoding="utf-8") == "foreign"
    assert {item.path for item in exc_info.value.retained} >= {root, child}


def test_retained_child_preserves_owned_parent_directory(tmp_path: Path) -> None:
    """A retained child inside an owned directory also keeps that directory."""
    with OwnedFileScope() as scope:
        root = scope.temp_dir(dir=tmp_path)
        child = scope.temp_file(dir=root)
        scope.retain(child)

    assert root.exists()
    assert child.exists()


def test_cleanup_failure_does_not_mask_primary_exception(tmp_path: Path) -> None:
    """Cleanup diagnostics attach to the primary exception."""
    replacement: Path | None = None

    with pytest.raises(ValueError, match="primary failure") as exc_info:
        with OwnedFileScope() as scope:
            replacement = scope.temp_file(dir=tmp_path)
            replacement.unlink()
            replacement.write_text("foreign", encoding="utf-8")
            raise ValueError("primary failure")

    assert replacement is not None
    assert replacement.read_text(encoding="utf-8") == "foreign"
    notes = getattr(exc_info.value, "__notes__", [])
    assert any(str(replacement) in note for note in notes)


def test_cleanup_continues_after_each_failure(tmp_path: Path) -> None:
    """Cleanup reports every changed path and does not stop at the first one."""
    changed: list[Path] = []

    with pytest.raises(OwnedFileCleanupError) as exc_info:
        with OwnedFileScope() as scope:
            for index in range(2):
                path = scope.temp_file(dir=tmp_path, prefix=f"changed-{index}-")
                path.unlink()
                path.write_text("foreign", encoding="utf-8")
                changed.append(path)

    assert {item.path for item in exc_info.value.retained} == set(changed)
    assert all(path.read_text(encoding="utf-8") == "foreign" for path in changed)


def test_scope_closes_open_handles_before_cleanup(tmp_path: Path) -> None:
    """A leaked owned handle closes before the path is removed."""
    handle = None
    path: Path | None = None

    with OwnedFileScope() as scope:
        path = scope.temp_file(dir=tmp_path)
        handle = scope.open(path, "w", encoding="utf-8")
        handle.write("private")

    assert handle is not None
    assert handle.closed
    assert path is not None and not path.exists()


def test_open_rejects_replaced_file_without_truncation(tmp_path: Path) -> None:
    """Opening an owned path does not modify a foreign replacement."""
    path: Path | None = None
    with pytest.raises(OwnedFileError, match="identity"):
        with OwnedFileScope() as scope:
            path = scope.temp_file(dir=tmp_path)
            path.unlink()
            path.write_text("foreign", encoding="utf-8")
            scope.open(path, "w", encoding="utf-8")

    assert path is not None and path.read_text(encoding="utf-8") == "foreign"


def test_owned_scratch_root_cleans_children_and_keeps_workspace(tmp_path: Path) -> None:
    """Recursive cleanup stays inside the created root and does not follow links."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    work_product = workspace / "agent-output.txt"
    work_product.write_text("retain", encoding="utf-8")

    with OwnedFileScope() as scope:
        scratch = scope.temp_dir(dir=tmp_path, prefix="scratch-")
        nested = scratch / "nested"
        nested.mkdir()
        (nested / "child.txt").write_text("scratch", encoding="utf-8")
        (scratch / "workspace-link").symlink_to(workspace, target_is_directory=True)

    assert not scratch.exists()
    assert work_product.read_text(encoding="utf-8") == "retain"
