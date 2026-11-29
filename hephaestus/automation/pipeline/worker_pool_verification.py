"""Helpers extracted from worker_pool.py: verification."""

from __future__ import annotations

import csv
import hashlib
import io
import shutil
import sys
from pathlib import Path

from hephaestus.config.child_environments import (
    build_host_verification_env,
)
from hephaestus.io.utils import write_secure

from .worker_pool_host import (
    _HOST_RUNTIME_CACHE_FORMAT,
    _HOST_RUNTIME_MANIFEST_HEADER,
)


def _host_verification_env(
    scratch: Path,
    executable: str,
    runtime_environment: Path,
    git_executable: str | None = None,
) -> dict[str, str]:
    """Build the minimal disposable environment for host verification.

    Deliberately do not inherit the automation process environment: a PR test
    must not receive GitHub, package-index, or cloud credentials by accident.
    The executable is resolved before this point, so ``PATH`` only needs its
    containing directory and the platform defaults.
    """
    # Keep environment paths consistent with the physical paths granted to
    # sandbox-exec; on macOS, /var is an alias for /private/var.
    scratch = scratch.resolve()
    runtime_environment = runtime_environment.resolve()
    home = scratch / "home"
    temporary = scratch / "tmp"
    cache = scratch / "cache"
    for directory in (home, temporary, cache):
        directory.mkdir(parents=True, exist_ok=True)

    return build_host_verification_env(
        home=home,
        temporary=temporary,
        cache=cache,
        runtime_environment=runtime_environment,
        executable=Path(executable),
        git_executable=Path(git_executable) if git_executable else None,
    )


def _host_runtime_fingerprint(runtime: Path) -> str:
    """Return a stable cache key for a host process's installed runtime."""
    hasher = hashlib.sha256()
    hasher.update(_HOST_RUNTIME_CACHE_FORMAT)
    hasher.update(sys.version.encode())
    try:
        hasher.update((runtime / "pyvenv.cfg").read_bytes())
    except OSError:
        hasher.update(str(runtime).encode())
    manifests = sorted(
        (
            *runtime.rglob("*.dist-info/RECORD"),
            *runtime.rglob("*.egg-info/PKG-INFO"),
        ),
        key=lambda path: path.as_posix(),
    )
    for manifest in manifests:
        hasher.update(manifest.relative_to(runtime).as_posix().encode())
        hasher.update(b"\0")
        hasher.update(manifest.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def _seal_host_runtime(runtime: Path) -> None:
    """Remove write bits without following runtime symlinks."""
    for path in (runtime, *runtime.rglob("*")):
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        path.chmod(mode & ~0o222)


def _rewrite_runtime_launchers(runtime: Path, source_runtime: Path) -> None:
    """Point copied console-script shebangs at the sealed runtime.

    A uv-managed environment records its original ``.venv`` path in console
    scripts such as ``bin/mypy``. The verifier copies that environment outside
    the mutable checkout, so those launchers must name the copied interpreter
    before the runtime is sealed.
    """
    source_path = str(source_runtime.resolve()).encode()
    target_path = str(runtime.resolve()).encode()
    source_prefix = b"#!" + source_path
    target_prefix = b"#!" + target_path
    shell_source_prefix = b"'''exec' '" + source_path + b"/"
    shell_target_prefix = b"'''exec' '" + target_path + b"/"
    for launcher in (runtime / "bin").iterdir():
        if launcher.is_symlink() or not launcher.is_file():
            continue
        try:
            content = launcher.read_bytes()
        except OSError:
            continue
        first_line, separator, remainder = content.partition(b"\n")
        if first_line.startswith(source_prefix):
            launcher.write_bytes(
                target_prefix + first_line[len(source_prefix) :] + separator + remainder
            )
            continue
        if first_line != b"#!/bin/sh":
            continue
        trampoline, trampoline_separator, script = remainder.partition(b"\n")
        if not (
            trampoline.startswith(shell_source_prefix) and trampoline.endswith(b'\' "$0" "$@"')
        ):
            continue
        launcher.write_bytes(
            first_line
            + separator
            + shell_target_prefix
            + trampoline[len(shell_source_prefix) :]
            + trampoline_separator
            + script
        )


def _sealed_runtime_marker(target: Path) -> Path:
    """Return the immutable completion marker for a cached runtime."""
    return target.with_name(f"{target.name}.sealed")


def _sealed_runtime_manifest(target: Path) -> Path:
    """Return the verifier-owned file manifest for a cached runtime."""
    return target.with_name(f"{target.name}.manifest")


def _sealed_runtime_marker_matches(target: Path) -> bool:
    """Return whether *target* has this verifier's structurally valid marker."""
    marker = _sealed_runtime_marker(target)
    try:
        return (
            target.is_dir()
            and not target.is_symlink()
            and marker.is_file()
            and not marker.is_symlink()
            and marker.read_text(encoding="utf-8") == f"{target.name}\n"
            and not (marker.stat().st_mode & 0o222)
        )
    except OSError:
        return False


def _runtime_manifest_entries(runtime: Path) -> tuple[str, ...]:
    """Return verifier-owned relative paths that must exist in a runtime cache."""
    root = runtime.resolve()
    entries: set[str] = set()
    for required in (runtime / "pyvenv.cfg", runtime / "bin" / "python"):
        candidate = required.resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise FileNotFoundError(required)
        entries.add(candidate.relative_to(root).as_posix())
    for path in runtime.rglob("*"):
        if not path.is_file():
            continue
        candidate = path.resolve()
        if not candidate.is_relative_to(root):
            raise FileNotFoundError(path)
        entries.add(candidate.relative_to(root).as_posix())
    return tuple(sorted(entries))


def _write_sealed_runtime_manifest(target: Path) -> None:
    """Persist the expected runtime-cache files outside the sealed directory."""
    content = io.StringIO()
    writer = csv.writer(content, lineterminator="\n")
    writer.writerow([_HOST_RUNTIME_MANIFEST_HEADER, target.name])
    for entry in _runtime_manifest_entries(target):
        writer.writerow([entry])
    write_secure(
        _sealed_runtime_manifest(target),
        content.getvalue(),
        permissions=0o400,
    )


def _sealed_runtime_manifest_matches(target: Path) -> bool:
    """Return whether the verifier-owned manifest matches files in *target*."""
    manifest_path = _sealed_runtime_manifest(target)
    try:
        root = target.resolve()
        if (
            not manifest_path.is_file()
            or manifest_path.is_symlink()
            or manifest_path.stat().st_mode & 0o222
        ):
            return False
        with manifest_path.open(encoding="utf-8", newline="") as manifest:
            reader = csv.reader(manifest)
            if next(reader, None) != [_HOST_RUNTIME_MANIFEST_HEADER, target.name]:
                return False
            for row in reader:
                if len(row) != 1 or not row[0]:
                    return False
                candidate = (root / row[0]).resolve()
                if not candidate.is_relative_to(root) or not candidate.is_file():
                    return False
    except (OSError, csv.Error):
        return False
    return True


def _is_sealed_runtime_cache(target: Path) -> bool:
    """Return whether *target* is marked, sealed, and manifest-complete."""
    return _sealed_runtime_marker_matches(target) and _sealed_runtime_manifest_matches(target)


def _remove_corrupted_sealed_runtime(target: Path) -> None:
    """Remove a marked cache after making its sealed directories removable."""
    for path in (target, *target.rglob("*")):
        if path.is_symlink():
            continue
        path.chmod(path.stat().st_mode | (0o700 if path.is_dir() else 0o600))
    shutil.rmtree(target)
    _sealed_runtime_marker(target).unlink()
    _sealed_runtime_manifest(target).unlink(missing_ok=True)
