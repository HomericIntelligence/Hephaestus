"""Install and remove the Linux x86_64 host-Codex Podman adapter.

This module binds the host-installed Codex executable and the self-contained
adapter wheel into one locked deployment. It has no downloaded release
artifact: the executable on the host is the source of truth and is measured at
install time, never pinned to a fixed version.

The installer refuses an unsupported host, a missing Podman executable, or a
wheel that does not match the tracked release catalog. It builds the owner-only
extracted tree, writes the canonical deployment lock beside it, and records the
deployment through the confined install-state store. Real container lifecycle
remains untested on hosts without Podman and is deferred to the real-host
e2e in Slice D.

Removal is conservative: it journals the removal and deletes the active and
prior records from the install-state store. The extracted tree, deployment
lock, and wheel are preserved as evidence.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, ClassVar, Self, cast

from hephaestus.agents.agent_isolation import AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
from hephaestus.agents.codex_adapter_admission import (
    CodexAdapterDeploymentLockV2,
    CodexAdapterDeploymentLockV3,
    LockedTreeFileV1,
)
from hephaestus.agents.codex_isolation import parse_version_output
from hephaestus.automation.codex_adapter_distribution import (
    InstallStateRecord,
    InstallStateStore,
    canonical_json,
)
from hephaestus.config.child_environments import read_approved_parent_env
from hephaestus.fleet.provider import (
    ProviderError,
    read_provider_version,
    resolve_codex_installation,
)
from hephaestus.io.utils import write_secure

LINUX_RELEASE_CATALOG_FILENAME = "codex_adapter_release_catalog_linux.json"
LINUX_RELEASE_SCHEMA_VERSION = 1
LINUX_X86_64_TARGET = "x86_64-unknown-linux-musl"
LINUX_X86_64_GUEST_PLATFORM = "x86_64-linux"
# path-reference-exempt: external adapter entry-point group, not a module
ADAPTER_ENTRY_POINT_GROUP = AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
ADAPTER_ENTRY_POINT_NAME = "podman-linux"
ADAPTER_ENTRY_POINT_MODULE = "agent_isolation_adapter.lifecycle"
ADAPTER_ENTRY_POINT_FACTORY = "factory"
ADAPTER_RELEASE_ID = "linux-x86_64-host"
PODMAN_OWNERSHIP = "operator-owned-compatible"
_STATE_MODE = 0o700
_STATE_FILE_MODE = 0o600
_MAX_CATALOG_BYTES = 64 * 1024
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z")
_RELAY_ENDPOINT_RE = re.compile(r"https://([A-Za-z0-9.-]+)(?::([1-9][0-9]{0,4}))?(?:/[^\s]*)?")
_RELAY_ENDPOINT_MAX_LENGTH = 256
_ARCHIVE_SUFFIX = ".whl"

logger = logging.getLogger(__name__)


class LinuxAdapterInstallError(RuntimeError):
    """Report one fail-closed host, wheel, tree, or lock failure."""


def _digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _stream_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _text_validator(value: object, label: str) -> str:
    if not isinstance(value, str) or _TEXT_RE.fullmatch(value) is None:
        raise LinuxAdapterInstallError(f"{label} is invalid")
    return value


def _ref_validator(value: object, label: str) -> str:
    if not isinstance(value, str) or _REF_RE.fullmatch(value) is None:
        raise LinuxAdapterInstallError(f"{label} is invalid")
    return value


def _digest_validator(value: object, label: str) -> str:
    if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
        raise LinuxAdapterInstallError(f"{label} is invalid")
    return value


def _relay_endpoint_validator(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value.encode("utf-8")) > _RELAY_ENDPOINT_MAX_LENGTH
        or value.count("https://") != 1
    ):
        raise LinuxAdapterInstallError(f"{label} is invalid")
    match = _RELAY_ENDPOINT_RE.fullmatch(value)
    if (
        match is None
        or match.group(1).lower().startswith("placeholder")
        or (match.group(2) is not None and int(match.group(2)) > 65535)
    ):
        raise LinuxAdapterInstallError(f"{label} is invalid")
    return value


def _integer_validator(minimum: int, maximum: int) -> Callable[[object, str], int]:
    def validate(value: object, label: str) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise LinuxAdapterInstallError(f"{label} is out of range")
        return value

    return validate


def _boolean_validator(expected: bool) -> Callable[[object, str], bool]:
    def validate(value: object, label: str) -> bool:
        if value is not expected:
            raise LinuxAdapterInstallError(f"{label} is invalid")
        return expected

    return validate


def _enum(allowed: tuple[str, ...]) -> Callable[[object, str], str]:
    def validate(value: object, label: str) -> str:
        if not isinstance(value, str) or value not in allowed:
            raise LinuxAdapterInstallError(f"{label} is invalid")
        return value

    return validate


def _tuple_text_validator(minimum: int) -> Callable[[object, str], tuple[str, ...]]:
    def validate(value: object, label: str) -> tuple[str, ...]:
        if (
            not isinstance(value, list)
            or len(value) < minimum
            or any(not isinstance(item, str) or _TEXT_RE.fullmatch(item) is None for item in value)
        ):
            raise LinuxAdapterInstallError(f"{label} is invalid")
        return tuple(value)

    return validate


def _tuple_int_validator(minimum: int, maximum: int) -> Callable[[object, str], tuple[int, ...]]:
    def validate(value: object, label: str) -> tuple[int, ...]:
        if not isinstance(value, list) or not value:
            raise LinuxAdapterInstallError(f"{label} is invalid")
        converted: list[int] = []
        for item in value:
            if type(item) is not int or not minimum <= item <= maximum:
                raise LinuxAdapterInstallError(f"{label} is out of range")
            converted.append(item)
        if len(set(converted)) != len(converted):
            raise LinuxAdapterInstallError(f"{label} must be unique")
        return tuple(sorted(converted))

    return validate


@dataclass(frozen=True, slots=True)
class _StrictModel:
    _FIELDS: ClassVar[dict[str, Callable[[object, str], Any]]] = {}


def _build_strict[StrictT: _StrictModel](model: type[StrictT], value: object) -> StrictT:
    if not isinstance(value, Mapping) or set(value) != set(model._FIELDS):
        raise LinuxAdapterInstallError(f"{model.__name__} has an invalid field set")
    converted = {
        name: validator(value[name], f"{model.__name__}.{name}")
        for name, validator in model._FIELDS.items()
    }
    factory = cast(Callable[..., StrictT], model)
    return factory(**converted)


@dataclass(frozen=True, slots=True)
class LinuxReleaseCatalog(_StrictModel):
    """Bind the Linux x86_64 host-Codex release identity."""

    schema_version: int
    host_operating_system: str
    host_architecture: str
    host_provider: str
    host_rootless: bool
    adapter_name: str
    adapter_version: str
    adapter_wheel_asset: str
    wheel_tags: tuple[str, ...]
    adapter_entry_point_group: str
    adapter_entry_point_name: str
    adapter_entry_point_module: str
    adapter_entry_point_factory: str
    base_image_ref: str
    base_image_digest: str
    forwarder_image_ref: str
    forwarder_image_digest: str
    relay_endpoint: str
    relay_max_body_bytes: int
    cpu_count: int
    memory_mib: int
    disk_gib: int
    related_issues: tuple[int, ...]

    _FIELDS: ClassVar[dict[str, Callable[[object, str], Any]]] = {
        "schema_version": _integer_validator(1, 1),
        "host_operating_system": _enum(("linux",)),
        "host_architecture": _enum(("x86_64",)),
        "host_provider": _enum(("podman",)),
        "host_rootless": _boolean_validator(True),
        "adapter_name": _text_validator,
        "adapter_version": _text_validator,
        "adapter_wheel_asset": _text_validator,
        "wheel_tags": _tuple_text_validator(3),
        "adapter_entry_point_group": _enum((ADAPTER_ENTRY_POINT_GROUP,)),
        "adapter_entry_point_name": _enum((ADAPTER_ENTRY_POINT_NAME,)),
        "adapter_entry_point_module": _enum((ADAPTER_ENTRY_POINT_MODULE,)),
        "adapter_entry_point_factory": _enum((ADAPTER_ENTRY_POINT_FACTORY,)),
        "base_image_ref": _ref_validator,
        "base_image_digest": _digest_validator,
        "forwarder_image_ref": _ref_validator,
        "forwarder_image_digest": _digest_validator,
        "relay_endpoint": _relay_endpoint_validator,
        "relay_max_body_bytes": _integer_validator(1, 1 << 20),
        "cpu_count": _integer_validator(1, 64),
        "memory_mib": _integer_validator(1024, 262144),
        "disk_gib": _integer_validator(1, 4096),
        "related_issues": _tuple_int_validator(1, 1_000_000),
    }

    @classmethod
    def from_mapping(cls, value: object) -> Self:
        """Build one strict catalog without implicit defaults."""
        catalog = _build_strict(cls, value)
        if len(catalog.wheel_tags) != 3:
            raise LinuxAdapterInstallError("wheel_tags must have exactly three entries")
        expected_asset = (
            f"{catalog.adapter_name.replace('-', '_')}-{catalog.adapter_version}"
            f"-{'-'.join(catalog.wheel_tags)}.whl"
        )
        if catalog.adapter_wheel_asset != expected_asset:
            raise LinuxAdapterInstallError("adapter wheel asset does not match its tags")
        return catalog

    def to_mapping(self) -> dict[str, Any]:
        """Return the canonical-JSON-ready representation of this catalog."""
        return {
            field.name: list(getattr(self, field.name))
            if isinstance(getattr(self, field.name), tuple)
            else getattr(self, field.name)
            for field in fields(self)
        }


def load_linux_release_catalog(
    path: Path | None = None,
) -> tuple[LinuxReleaseCatalog, Path, str]:
    """Return the catalog, its source path, and the digest of its bytes."""
    target = path if path is not None else Path(__file__).with_name(LINUX_RELEASE_CATALOG_FILENAME)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise LinuxAdapterInstallError("Linux release catalog is not readable") from exc
    if not data or len(data) > _MAX_CATALOG_BYTES:
        raise LinuxAdapterInstallError("Linux release catalog has an invalid size")
    try:
        decoded = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LinuxAdapterInstallError("Linux release catalog is not canonical") from exc
    if data != canonical_json(decoded):
        raise LinuxAdapterInstallError("Linux release catalog is not canonical")
    return LinuxReleaseCatalog.from_mapping(decoded), target, _digest_bytes(data)


@dataclass(frozen=True, slots=True)
class HostCodexIdentity:
    """Bind the host-installed Codex executable measured at install time."""

    executable_path: str
    version_output: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class VerifiedWheel:
    """Bind the retained wheel to its digest and tags."""

    path: str
    sha256: str
    tags: tuple[str, ...]


def collect_host_codex(
    command: tuple[str, ...] | list[str] = ("codex",),
    *,
    timeout: float = 5.0,
) -> HostCodexIdentity:
    """Resolve, measure, and hash the installed host Codex executable."""
    try:
        installation = resolve_codex_installation(command)
    except ProviderError as exc:
        raise LinuxAdapterInstallError(f"host Codex is unavailable: {exc}") from exc
    executable = Path(installation.executable)
    if not executable.is_absolute() or executable.is_symlink():
        raise LinuxAdapterInstallError("host Codex executable is not an absolute regular file")
    try:
        metadata = executable.stat()
    except OSError as exc:
        raise LinuxAdapterInstallError("host Codex executable is unavailable") from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o111 == 0:
        raise LinuxAdapterInstallError("host Codex executable is not an executable file")
    try:
        version_output = read_provider_version(
            (str(executable),),
            env=read_approved_parent_env(),
            timeout=timeout,
        )
    except ProviderError as exc:
        raise LinuxAdapterInstallError(f"host Codex version is unavailable: {exc}") from exc
    if parse_version_output(version_output) is None:
        raise LinuxAdapterInstallError("host Codex version output is invalid")
    return HostCodexIdentity(
        executable_path=str(executable),
        version_output=version_output,
        sha256=_stream_digest(executable),
        size=metadata.st_size,
    )


def verify_adapter_wheel(
    wheel_path: Path,
    catalog: LinuxReleaseCatalog,
) -> VerifiedWheel:
    """Verify the wheel against the catalog without extracting it."""
    path = Path(wheel_path)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise LinuxAdapterInstallError("adapter wheel is not an absolute regular file")
    if path.name != catalog.adapter_wheel_asset:
        raise LinuxAdapterInstallError("adapter wheel does not match the release catalog")
    if not zipfile.is_zipfile(path):
        raise LinuxAdapterInstallError("adapter wheel is not a zip archive")
    stem = path.name[: -len(_ARCHIVE_SUFFIX)]
    tags = tuple(stem.rsplit("-", 3)[-3:])
    if tags != catalog.wheel_tags:
        raise LinuxAdapterInstallError("adapter wheel tags do not match the release catalog")
    return VerifiedWheel(str(path), _stream_digest(path), tags)


def _zip_check_entry(name: str) -> None:
    if not name or name.startswith("/"):
        raise LinuxAdapterInstallError("adapter wheel contains an unsafe entry")
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise LinuxAdapterInstallError("adapter wheel contains an unsafe entry")


def _extract_wheel(archive: zipfile.ZipFile, root: Path) -> None:
    resolved_root = root.resolve()
    for info in archive.infolist():
        name = info.filename
        _zip_check_entry(name)
        if name.endswith("/"):
            continue
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise LinuxAdapterInstallError("adapter wheel contains a link")
        if stat.S_ISDIR(mode):
            continue
        destination = root / name
        resolved_parent = destination.parent.resolve()
        if not resolved_parent.is_relative_to(resolved_root):
            raise LinuxAdapterInstallError("adapter wheel contains an unsafe entry")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source:
            with destination.open("wb") as target:
                shutil.copyfileobj(source, target)
        if mode:
            os.chmod(destination, mode & 0o777)


def _manifest_tree(root: Path) -> tuple[tuple[LockedTreeFileV1, ...], str]:
    manifest: list[LockedTreeFileV1] = []
    for file_path in sorted(root.rglob("*")):
        if file_path.is_symlink() or not file_path.is_file():
            continue
        relative = file_path.relative_to(root).as_posix()
        metadata = file_path.stat()
        manifest.append(
            LockedTreeFileV1(
                path=relative,
                sha256=_stream_digest(file_path),
                size=metadata.st_size,
                mode=stat.S_IMODE(metadata.st_mode),
            )
        )
    manifest.sort(key=lambda item: item.path)
    if not manifest:
        raise LinuxAdapterInstallError("installed tree is empty")
    manifest_value = [
        {"mode": item.mode, "path": item.path, "sha256": item.sha256, "size": item.size}
        for item in manifest
    ]
    return tuple(manifest), _digest_bytes(canonical_json(manifest_value))


def build_installed_tree(
    wheel_path: Path,
    tree_root: Path,
    *,
    expected_tags: tuple[str, ...],
) -> tuple[Path, tuple[LockedTreeFileV1, ...], str]:
    """Extract the wheel into an owner-only tree and bind it in a manifest."""
    del expected_tags  # verified by the caller against the catalog
    path = Path(wheel_path)
    root = Path(tree_root)
    if root.exists():
        raise LinuxAdapterInstallError("installed tree already exists")
    parent = root.parent
    if parent.is_symlink() or not parent.is_dir():
        raise LinuxAdapterInstallError("installed tree parent is not a real directory")
    root.mkdir(mode=_STATE_MODE)
    root.chmod(_STATE_MODE)
    try:
        with zipfile.ZipFile(path) as archive:
            _extract_wheel(archive, root)
        manifest, tree_sha256 = _manifest_tree(root)
        return root, manifest, tree_sha256
    except LinuxAdapterInstallError:
        shutil.rmtree(root, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise LinuxAdapterInstallError("adapter wheel tree cannot be built") from None


_UNCONFIGURED_IMAGE_DIGEST = "0" * 64
_GUEST_IMAGE_PULL_TIMEOUT_SECONDS = 300.0
_GUEST_IMAGE_INSPECT_TIMEOUT_SECONDS = 30.0


def _podman_run(args: tuple[str, ...], timeout: float) -> str:
    """Run one podman command and return its stdout.

    This is the subprocess seam: hermetic tests replace this function instead
    of spawning podman.
    """
    completed = subprocess.run(
        ["podman", *args],
        capture_output=True,
        check=True,
        timeout=timeout,
        env=read_approved_parent_env(),
    )
    return completed.stdout.decode("utf-8", errors="replace")


def stage_guest_image(catalog: LinuxReleaseCatalog) -> None:
    """Pull and verify the guest base image before the lock is written.

    The deployment lock binds the image digest. Writing the lock before the
    image exists on the host produces a deployment that fails at the first
    guest run. Pull by the exact ref@digest, then verify that the local image
    reports the catalog digest. An unconfigured catalog raises before the
    pull; the install failure path then leaves no lock and no active record.
    """
    ref = catalog.base_image_ref
    digest = catalog.base_image_digest
    if ref.startswith("PLACEHOLDER") or digest == _UNCONFIGURED_IMAGE_DIGEST:
        raise LinuxAdapterInstallError(
            "guest base image is not configured; set base_image_ref and "
            "base_image_digest in the release catalog"
        )
    image = f"{ref}@sha256:{digest}"
    try:
        _podman_run(("pull", image), timeout=_GUEST_IMAGE_PULL_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise LinuxAdapterInstallError(
            "podman is unavailable on this host; install podman or correct the host check"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise LinuxAdapterInstallError(
            f"guest base image pull failed for {image}; check registry "
            "authentication (podman login) and network access"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise LinuxAdapterInstallError(f"guest base image pull timed out for {image}") from exc
    try:
        local = _podman_run(
            ("image", "inspect", "--format", "{{index .RepoDigests 0}}", image),
            timeout=_GUEST_IMAGE_INSPECT_TIMEOUT_SECONDS,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise LinuxAdapterInstallError(f"guest base image verification failed for {image}") from exc
    if local != image and not local.endswith(f"@sha256:{digest}"):
        raise LinuxAdapterInstallError(
            f"guest base image digest mismatch: catalog expects {digest}, "
            f"local image reports {local or '<empty>'}"
        )


@dataclass(frozen=True, slots=True)
class StagedForwarder:
    """Bind the staged host forwarder executable."""

    path: str
    sha256: str
    size: int


_FORWARDER_IMAGE_BINARY = "/relay-forwarder"
_FORWARDER_FILE_NAME = "relay-forwarder"
_FORWARDER_PULL_TIMEOUT_SECONDS = 300.0
_FORWARDER_INSPECT_TIMEOUT_SECONDS = 30.0
_FORWARDER_EXTRACT_TIMEOUT_SECONDS = 60.0


def _forwarder_configured(catalog: LinuxReleaseCatalog) -> bool:
    return (
        not catalog.forwarder_image_ref.startswith("PLACEHOLDER")
        and catalog.forwarder_image_digest != _UNCONFIGURED_IMAGE_DIGEST
    )


def _pull_forwarder_image(image: str, digest: str) -> None:
    """Pull one digest-pinned forwarder image and verify its local digest."""
    try:
        _podman_run(("pull", image), timeout=_FORWARDER_PULL_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise LinuxAdapterInstallError(
            "podman is unavailable on this host; install podman or correct the host check"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise LinuxAdapterInstallError(
            f"relay forwarder image pull failed for {image}; check registry "
            "authentication (podman login) and network access"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise LinuxAdapterInstallError(f"relay forwarder image pull timed out for {image}") from exc
    try:
        local = _podman_run(
            ("image", "inspect", "--format", "{{index .RepoDigests 0}}", image),
            timeout=_FORWARDER_INSPECT_TIMEOUT_SECONDS,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise LinuxAdapterInstallError(
            f"relay forwarder image verification failed for {image}"
        ) from exc
    if local != image and not local.endswith(f"@sha256:{digest}"):
        raise LinuxAdapterInstallError(
            f"relay forwarder image digest mismatch: catalog expects {digest}, "
            f"local image reports {local or '<empty>'}"
        )


def _extract_forwarder_binary(image: str, digest: str, destination: Path) -> None:
    """Copy the static forwarder binary out of one local image."""
    container = f"hephaestus-forwarder-{digest[:16]}-{secrets.token_hex(4)}"
    created = False
    try:
        _podman_run(
            ("create", "--name", container, image),
            timeout=_FORWARDER_EXTRACT_TIMEOUT_SECONDS,
        )
        created = True
        _podman_run(
            ("cp", f"{container}:{_FORWARDER_IMAGE_BINARY}", str(destination)),
            timeout=_FORWARDER_EXTRACT_TIMEOUT_SECONDS,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise LinuxAdapterInstallError("relay forwarder extraction failed") from exc
    finally:
        if created:
            try:
                _podman_run(
                    ("rm", "--force", container),
                    timeout=_FORWARDER_EXTRACT_TIMEOUT_SECONDS,
                )
            except (
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                FileNotFoundError,
            ) as exc:
                logger.warning(
                    "could not remove temporary forwarder container %s (%s); "
                    "remove it with: podman rm --force %s",
                    container,
                    exc,
                    container,
                )
    if destination.is_symlink() or not destination.is_file():
        raise LinuxAdapterInstallError("relay forwarder extraction failed")


def stage_forwarder(catalog: LinuxReleaseCatalog, staging_root: Path) -> StagedForwarder:
    """Pull, verify, and extract the host forwarder executable.

    The forwarder image is digest-pinned in the catalog. Pull it by the exact
    ref@digest, verify the local image digest, then extract the static binary
    from the image into an owner-only staging directory and measure it. An
    unconfigured catalog raises before the pull.
    """
    if not _forwarder_configured(catalog):
        raise LinuxAdapterInstallError(
            "relay forwarder image is not configured; set forwarder_image_ref and "
            "forwarder_image_digest in the release catalog"
        )
    digest = catalog.forwarder_image_digest
    image = f"{catalog.forwarder_image_ref}@sha256:{digest}"
    _pull_forwarder_image(image, digest)
    root = Path(staging_root)
    if root.is_symlink():
        raise LinuxAdapterInstallError("forwarder staging root is a symlink")
    if root.exists() and not root.is_dir():
        raise LinuxAdapterInstallError("forwarder staging root is not a directory")
    if root.exists() and stat.S_IMODE(root.stat().st_mode) != _STATE_MODE:
        raise LinuxAdapterInstallError("forwarder staging root must be mode 0700 (owner-only)")
    if not root.exists():
        root.mkdir(mode=_STATE_MODE)
    destination = root / _FORWARDER_FILE_NAME
    if destination.exists() or destination.is_symlink():
        raise LinuxAdapterInstallError("relay forwarder destination already exists")
    try:
        _extract_forwarder_binary(image, digest, destination)
        destination.chmod(0o755)
        size = destination.stat().st_size
    except LinuxAdapterInstallError:
        if destination.is_symlink() or destination.exists():
            try:
                destination.unlink()
            except OSError as exc:
                logger.warning(
                    "could not remove the failed forwarder extraction at %s: %s",
                    destination,
                    exc,
                )
        raise
    if size <= 0:
        destination.unlink(missing_ok=True)
        raise LinuxAdapterInstallError("relay forwarder extraction failed")
    return StagedForwarder(path=str(destination), sha256=_stream_digest(destination), size=size)


def build_deployment_lock(
    *,
    catalog: LinuxReleaseCatalog,
    wheel_path: Path,
    wheel_sha256: str,
    wheel_tags: tuple[str, ...],
    tree_root: Path,
    manifest: tuple[LockedTreeFileV1, ...],
    tree_sha256: str,
    host_codex: HostCodexIdentity,
    forwarder: StagedForwarder | None = None,
) -> tuple[CodexAdapterDeploymentLockV2 | CodexAdapterDeploymentLockV3, bytes]:
    """Build and validate one deployment lock for the host Codex."""
    lock_value = {
        "schema_version": 2,
        "adapter_distribution": catalog.adapter_name,
        "adapter_version": catalog.adapter_version,
        "deployment_lock_version": 2,
        "wheel_path": str(wheel_path),
        "wheel_sha256": wheel_sha256,
        "wheel_tags": list(wheel_tags),
        "installed_tree_root": str(tree_root),
        "installed_tree_manifest": [
            {"mode": item.mode, "path": item.path, "sha256": item.sha256, "size": item.size}
            for item in manifest
        ],
        "installed_tree_sha256": tree_sha256,
        "entry_point_group": catalog.adapter_entry_point_group,
        "entry_point_name": catalog.adapter_entry_point_name,
        "entry_point_module": catalog.adapter_entry_point_module,
        "entry_point_factory": catalog.adapter_entry_point_factory,
        "adapter_api_version": 1,
        "request_schema_version": 1,
        "prepared_schema_version": 1,
        "result_schema_version": 1,
        "guest_image_sha256": catalog.base_image_digest,
        "guest_image_platform": LINUX_X86_64_GUEST_PLATFORM,
        "codex_target": LINUX_X86_64_TARGET,
        "codex_version_output": host_codex.version_output,
        "codex_executable_size": host_codex.size,
        "extracted_elf_path": host_codex.executable_path,
        "extracted_elf_sha256": host_codex.sha256,
    }
    if _forwarder_configured(catalog):
        if (
            catalog.base_image_ref.startswith("PLACEHOLDER")
            or catalog.base_image_digest == _UNCONFIGURED_IMAGE_DIGEST
        ):
            raise LinuxAdapterInstallError(
                "guest base image is not configured; set base_image_ref and "
                "base_image_digest in the release catalog"
            )
        if forwarder is None:
            raise LinuxAdapterInstallError(
                "relay forwarder is not staged; stage the forwarder image before the lock"
            )
        lock_value.update(
            {
                "schema_version": 3,
                "deployment_lock_version": 3,
                "request_schema_version": 3,
                "guest_image_ref": catalog.base_image_ref,
                "relay_endpoint": catalog.relay_endpoint,
                "relay_max_body_bytes": catalog.relay_max_body_bytes,
                "forwarder_path": forwarder.path,
                "forwarder_sha256": forwarder.sha256,
                "forwarder_executable_size": forwarder.size,
            }
        )
        data = canonical_json(lock_value)
        try:
            return CodexAdapterDeploymentLockV3.from_bytes(data), data
        except Exception as exc:
            raise LinuxAdapterInstallError(f"deployment lock could not be built: {exc}") from exc
    logger.warning(
        "relay forwarder image is not configured; set forwarder_image_ref and "
        "forwarder_image_digest in the release catalog; writing a version-2 "
        "deployment lock without the provider relay"
    )
    data = canonical_json(lock_value)
    try:
        return CodexAdapterDeploymentLockV2.from_bytes(data), data
    except Exception as exc:
        raise LinuxAdapterInstallError(f"deployment lock could not be built: {exc}") from exc


@dataclass(frozen=True, slots=True)
class InstallResult:
    """Bind one completed installation to its artifacts and record."""

    install_root: str
    catalog_path: str
    catalog_sha256: str
    tree_root: str
    lock_path: str
    wheel_sha256: str
    record: InstallStateRecord
    lock: CodexAdapterDeploymentLockV2 | CodexAdapterDeploymentLockV3


def install_adapter(
    *,
    wheel_path: Path,
    install_root: Path,
    command: tuple[str, ...] | list[str] = ("codex",),
    catalog_path: Path | None = None,
    host_platform: str | None = None,
    host_machine: str | None = None,
    podman_available: bool | None = None,
    timeout: float = 5.0,
) -> InstallResult:
    """Install the host Codex adapter and record one locked deployment."""
    resolved_platform = platform.system().lower() if host_platform is None else host_platform
    resolved_machine = platform.machine() if host_machine is None else host_machine
    resolved_podman = (
        shutil.which("podman") is not None if podman_available is None else podman_available
    )
    if resolved_platform != "linux" or resolved_machine != "x86_64":
        raise LinuxAdapterInstallError("Codex Podman adapter requires linux/x86_64")
    if not resolved_podman:
        raise LinuxAdapterInstallError("podman is unavailable on this host")

    catalog, catalog_source, catalog_sha256 = load_linux_release_catalog(catalog_path)
    wheel = verify_adapter_wheel(wheel_path, catalog)

    root = Path(install_root)
    if root.is_symlink():
        raise LinuxAdapterInstallError("install root is a symlink")
    if root.exists() and not root.is_dir():
        raise LinuxAdapterInstallError("install root is not a directory")
    if root.exists() and stat.S_IMODE(root.stat().st_mode) != _STATE_MODE:
        raise LinuxAdapterInstallError("install root must be mode 0700 (owner-only)")
    if not root.exists():
        root.mkdir(mode=_STATE_MODE)

    tree_root = root / "extracted"
    lock_path = root / "deployment-lock.json"
    lock_path_created = False
    try:
        host_codex = collect_host_codex(command, timeout=timeout)
        _, manifest, tree_sha256 = build_installed_tree(
            Path(wheel.path), tree_root, expected_tags=wheel.tags
        )
        stage_guest_image(catalog)
        forwarder_root = root / "forwarder"
        forwarder: StagedForwarder | None = None
        if _forwarder_configured(catalog):
            forwarder = stage_forwarder(catalog, forwarder_root)
        lock, lock_bytes = build_deployment_lock(
            catalog=catalog,
            wheel_path=Path(wheel.path),
            wheel_sha256=wheel.sha256,
            wheel_tags=wheel.tags,
            tree_root=tree_root,
            manifest=manifest,
            tree_sha256=tree_sha256,
            host_codex=host_codex,
            forwarder=forwarder,
        )
        write_secure(lock_path, lock_bytes.decode("utf-8"), permissions=_STATE_FILE_MODE)
        lock_path_created = True
        record = InstallStateRecord.from_mapping(
            {
                "schema_version": 1,
                "release_id": ADAPTER_RELEASE_ID,
                "release_manifest_sha256": catalog_sha256,
                "machine_name": ADAPTER_RELEASE_ID,
                "podman_ownership": PODMAN_OWNERSHIP,
                "release_directory": str(root),
            }
        )
        store = InstallStateStore(root)
        store.write_active(record)
    except LinuxAdapterInstallError:
        shutil.rmtree(tree_root, ignore_errors=True)
        shutil.rmtree(root / "forwarder", ignore_errors=True)
        if lock_path_created:
            lock_path.unlink()
        raise
    except Exception as exc:
        shutil.rmtree(tree_root, ignore_errors=True)
        shutil.rmtree(root / "forwarder", ignore_errors=True)
        if lock_path_created:
            lock_path.unlink()
        raise LinuxAdapterInstallError(f"adapter installation failed: {exc}") from exc

    return InstallResult(
        install_root=str(root),
        catalog_path=str(catalog_source),
        catalog_sha256=catalog_sha256,
        tree_root=str(tree_root),
        lock_path=str(lock_path),
        wheel_sha256=wheel.sha256,
        record=record,
        lock=lock,
    )


def diagnose_install(root: Path) -> Any:
    """Report the observed install state without changing it."""
    return InstallStateStore(root).diagnose()


def remove_install(root: Path) -> InstallStateRecord:
    """Journal and delete the active and prior install records.

    The extracted tree, deployment lock, and wheel are preserved as evidence.
    """
    store = InstallStateStore(root)
    active = store.load_active()
    if active is None:
        raise LinuxAdapterInstallError("no active deployment")
    store.append_journal("remove", active.release_id)
    # Remove only the active and prior records; the tree is preserved.
    for path in (store.active_path, store.prior_active_path):
        if path.exists() and not path.is_symlink():
            path.unlink()
    return active
