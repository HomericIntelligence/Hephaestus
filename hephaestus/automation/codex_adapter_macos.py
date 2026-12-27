"""Load installed macOS V2 adapter evidence for production admission.

The install transaction writes the strict release metadata beside the
deployment lock. This module reconstructs the host-measured evidence from the
installed release directory without importing the adapter.
"""

from __future__ import annotations

import configparser
import hashlib
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from hephaestus.agents.agent_isolation import AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
from hephaestus.agents.codex_adapter_admission import MacosV2Evidence
from hephaestus.agents.codex_isolation import (
    CodexIsolationRequestV2,
    canonical_sha256,
)
from hephaestus.automation.codex_adapter_distribution import (
    RELEASE_CATALOG_FILENAME,
    RELEASE_MANIFEST_FILENAME,
    CodexAdapterDistributionError,
    DeploymentLockV2,
    InstallStateError,
    InstallStateRecord,
    InstallStateStore,
    ReleaseCatalog,
    ReleaseManifest,
    canonical_json,
    load_release_catalog,
    parse_deployment_lock_v2,
    parse_release_manifest,
    podman_paths,
)

_ADAPTER_PACKAGE = "agent_isolation_adapter"
_ENTRY_POINT_GROUP = AGENT_ISOLATION_ADAPTER_ENTRY_POINT_GROUP
_DIST_INFO_GLOB = "hephaestus_agent_isolation_adapter-*.dist-info"
_MAX_METADATA_BYTES = 256 * 1024
_READ_CHUNK_BYTES = 1024 * 1024


class MacosAdapterEvidenceError(RuntimeError):
    """Report one fail-closed macOS adapter evidence failure."""


@dataclass(frozen=True, slots=True)
class InstalledAdapterTree:
    """Hold the installed adapter sources verified by the admission owner."""

    root: Path
    files: Mapping[str, bytes]


@dataclass(frozen=True, slots=True)
class MacosV2Deployment:
    """Bind one installed macOS V2 deployment to its admission evidence."""

    lock_path: Path
    lock_bytes: bytes
    lock: DeploymentLockV2
    manifest: ReleaseManifest
    catalog: ReleaseCatalog
    install_state: InstallStateRecord
    package_version: str
    codex_artifact_path: Path
    evidence: MacosV2Evidence


def _require_regular_file(path: Path, label: str) -> None:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise MacosAdapterEvidenceError(f"{label} is unavailable") from exc
    if not stat.S_ISREG(metadata.st_mode) or path.is_symlink():
        raise MacosAdapterEvidenceError(f"{label} is not a regular file")


def _require_real_directory(path: Path, label: str) -> None:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise MacosAdapterEvidenceError(f"{label} is unavailable") from exc
    if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
        raise MacosAdapterEvidenceError(f"{label} is not a real directory")


def _read_metadata(path: Path, label: str) -> bytes:
    _require_regular_file(path, label)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise MacosAdapterEvidenceError(f"{label} is unreadable") from exc
    if not data or len(data) > _MAX_METADATA_BYTES:
        raise MacosAdapterEvidenceError(f"{label} exceeds the size limit")
    return data


def _file_sha256(path: Path, label: str) -> str:
    _require_regular_file(path, label)
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise MacosAdapterEvidenceError(f"{label} is unreadable") from exc
    return digest.hexdigest()


def _release_asset_path(release_root: Path, asset_name: str) -> Path:
    """Return one direct release asset without permitting path escape."""
    asset = Path(asset_name)
    if asset.name != asset_name or asset_name in {"", ".", ".."}:
        raise MacosAdapterEvidenceError("release asset name is not confined")
    return release_root / asset_name


def _site_packages_root(release_root: Path) -> Path:
    _require_real_directory(release_root, "release directory")
    venv = release_root / "venv"
    _require_real_directory(venv, "adapter venv")
    site_packages = tuple(
        sorted((venv / "lib").glob("python*/site-packages"), key=lambda path: path.name)
    )
    if len(site_packages) != 1:
        raise MacosAdapterEvidenceError("adapter venv site-packages is not unique")
    root = site_packages[0]
    _require_real_directory(root, "adapter site-packages")
    return root


def _entry_point_metadata(
    root: Path,
    selected_entry_point: str,
) -> tuple[str, str, str]:
    distributions = tuple(sorted(root.glob(_DIST_INFO_GLOB), key=lambda path: path.name))
    if len(distributions) != 1:
        raise MacosAdapterEvidenceError("adapter distribution metadata is not unique")
    dist_info_name = distributions[0].name
    prefix = "hephaestus_agent_isolation_adapter-"
    suffix = ".dist-info"
    if not dist_info_name.startswith(prefix) or not dist_info_name.endswith(suffix):
        raise MacosAdapterEvidenceError("adapter package version is unavailable")
    package_version = dist_info_name[len(prefix) : -len(suffix)]
    if not package_version:
        raise MacosAdapterEvidenceError("adapter package version is unavailable")
    entry_points_path = distributions[0] / "entry_points.txt"
    _require_regular_file(entry_points_path, "adapter entry points")
    try:
        entry_points_text = entry_points_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise MacosAdapterEvidenceError("adapter entry points are unreadable") from exc
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(entry_points_text)
        selected = parser[_ENTRY_POINT_GROUP][selected_entry_point]
    except (configparser.Error, KeyError) as exc:
        raise MacosAdapterEvidenceError("adapter entry point is unavailable") from exc
    module_name, separator, factory_name = selected.strip().partition(":")
    if not separator or not module_name or not factory_name:
        raise MacosAdapterEvidenceError("adapter entry point is invalid")
    return module_name, factory_name, package_version


def _read_package_files(root: Path) -> Mapping[str, bytes]:
    package_root = root / _ADAPTER_PACKAGE
    _require_real_directory(package_root, "adapter package")
    files: dict[str, bytes] = {}
    try:
        paths = sorted(package_root.rglob("*.py"))
    except OSError as exc:
        raise MacosAdapterEvidenceError("adapter package is unreadable") from exc
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise MacosAdapterEvidenceError("adapter package contains an invalid file")
        relative = path.relative_to(root).as_posix()
        try:
            files[relative] = path.read_bytes()
        except OSError as exc:
            raise MacosAdapterEvidenceError("adapter package file is unreadable") from exc
    if not files:
        raise MacosAdapterEvidenceError("adapter package is empty")
    return MappingProxyType(files)


def _read_installed_tree(
    release_root: Path,
    selected_entry_point: str,
) -> tuple[InstalledAdapterTree, str, str, str]:
    root = _site_packages_root(release_root)
    module_name, factory_name, package_version = _entry_point_metadata(
        root,
        selected_entry_point,
    )
    return (
        InstalledAdapterTree(root=root, files=_read_package_files(root)),
        module_name,
        factory_name,
        package_version,
    )


def load_macos_v2_deployment(
    lock_path: Path,
    expected_sha256: str,
    selected_entry_point: str,
) -> MacosV2Deployment:
    """Load one installed macOS V2 deployment and its host-measured evidence."""
    resolved_lock = Path(lock_path)
    if not resolved_lock.is_absolute():
        raise MacosAdapterEvidenceError("deployment lock path is not absolute")
    lock_bytes = _read_metadata(resolved_lock, "deployment lock")
    if hashlib.sha256(lock_bytes).hexdigest() != expected_sha256:
        raise MacosAdapterEvidenceError("deployment lock digest does not match expected value")
    try:
        lock = parse_deployment_lock_v2(lock_bytes)
    except CodexAdapterDistributionError as exc:
        raise MacosAdapterEvidenceError("deployment lock schema is invalid") from exc
    release_root = Path(lock.install_root)
    manifest_bytes = _read_metadata(
        release_root / RELEASE_MANIFEST_FILENAME,
        "release manifest",
    )
    catalog_path = release_root / RELEASE_CATALOG_FILENAME
    _read_metadata(catalog_path, "release catalog")
    try:
        manifest = parse_release_manifest(manifest_bytes)
        catalog = load_release_catalog(catalog_path)
    except CodexAdapterDistributionError as exc:
        raise MacosAdapterEvidenceError("release metadata is invalid") from exc
    install_state_path = Path(lock.install_state_path)
    install_root = install_state_path.parent.parent
    try:
        install_state = InstallStateStore(install_root).load_active()
    except InstallStateError as exc:
        raise MacosAdapterEvidenceError("install state is invalid") from exc
    if install_state is None:
        raise MacosAdapterEvidenceError("active deployment is absent")
    paths = podman_paths(install_root, lock.machine_image_asset)
    try:
        relay_policy_digest = hashlib.sha256(canonical_json(catalog.relay.to_mapping())).hexdigest()
        measured = {
            "podman_executable": _file_sha256(
                Path(lock.podman_executable_path), "Podman executable"
            ),
            "machine_image": _file_sha256(paths.machine_image, "machine image"),
            "oci_archive": _file_sha256(Path(lock.oci_archive_path), "OCI archive"),
            "relay_policy": relay_policy_digest,
            "adapter_wheel": _file_sha256(Path(lock.adapter_wheel_path), "adapter wheel"),
            "codex_artifact": _file_sha256(
                _release_asset_path(release_root, catalog.codex.artifact_asset),
                "Codex artifact",
            ),
        }
        installed_tree, module_name, factory_name, package_version = _read_installed_tree(
            release_root,
            selected_entry_point,
        )
    except MacosAdapterEvidenceError:
        raise
    except OSError as exc:
        raise MacosAdapterEvidenceError("release artifact is unreadable") from exc
    evidence = MacosV2Evidence(
        release_manifest=manifest,
        release_catalog=catalog,
        deployment_lock=lock,
        install_state=install_state,
        measured_digests=measured,
        installed_tree=installed_tree,
        installed_tree_digest=lock.adapter_wheel_sha256,
        entry_point_name=selected_entry_point,
        entry_point_module=module_name,
        entry_point_factory=factory_name,
    )
    return MacosV2Deployment(
        lock_path=resolved_lock,
        lock_bytes=lock_bytes,
        lock=lock,
        manifest=manifest,
        catalog=catalog,
        install_state=install_state,
        package_version=package_version,
        codex_artifact_path=_release_asset_path(release_root, catalog.codex.artifact_asset),
        evidence=evidence,
    )


def build_macos_v2_request(
    deployment: MacosV2Deployment,
    *,
    run_nonce: str,
    command: tuple[str, ...],
    environment: tuple[tuple[str, str], ...],
    prompt: str,
    worktree_path: Path,
    worktree_identity: Path,
    private_profile_path: Path,
    repository: str,
    issue: int,
    model: str,
    session: str,
    monotonic_deadline: float,
) -> CodexIsolationRequestV2:
    """Build one frozen macOS V2 request pinned to the loaded deployment."""
    lock = deployment.lock
    evidence = deployment.evidence
    if not worktree_path.is_absolute():
        raise MacosAdapterEvidenceError("worktree path is not absolute")
    if not worktree_identity.is_absolute():
        raise MacosAdapterEvidenceError("worktree identity is not absolute")
    if not private_profile_path.is_absolute():
        raise MacosAdapterEvidenceError("private profile path is not absolute")
    worktree = str(worktree_path.resolve(strict=False))
    identity = str(worktree_identity.resolve(strict=False))
    profile = str(private_profile_path.resolve(strict=False))
    resources = (
        lock.resources.cpu_count,
        lock.resources.memory_mib,
        lock.resources.disk_gib,
    )
    bindings = (
        lock.release_manifest_sha256,
        hashlib.sha256(deployment.lock_bytes).hexdigest(),
        lock.machine_name,
        lock.machine_image_sha256,
        lock.oci_archive_sha256,
        lock.relay_policy_sha256,
        ("darwin", "arm64", "applehv"),
        resources,
        str(deployment.codex_artifact_path),
        lock.codex_artifact_sha256,
        deployment.catalog.relay.allowed_endpoints,
        lock.adapter_wheel_sha256,
        evidence.installed_tree_digest,
    )
    session_identity = (
        repository,
        issue,
        "implementer",
        identity,
        model,
        session,
    )
    return CodexIsolationRequestV2(
        schema_version=2,
        run_nonce=run_nonce,
        entry_point_name=evidence.entry_point_name,
        adapter_api_version=lock.protocol.adapter_api_version,
        package_version=deployment.package_version,
        release_manifest_digest=bindings[0],
        deployment_lock_digest=bindings[1],
        machine_identity=bindings[2],
        machine_image_digest=bindings[3],
        oci_archive_digest=bindings[4],
        relay_policy_digest=bindings[5],
        supported_host=bindings[6],
        resources=bindings[7],
        codex_artifact_path=bindings[8],
        codex_artifact_digest=bindings[9],
        relay_endpoints=bindings[10],
        wheel_digest=bindings[11],
        installed_tree_digest=bindings[12],
        binding_digest=canonical_sha256(bindings),
        command=tuple(command),
        command_digest=canonical_sha256(tuple(command)),
        environment=tuple(environment),
        environment_digest=canonical_sha256(tuple(environment)),
        prompt=prompt,
        prompt_digest=canonical_sha256(prompt),
        worktree_path=worktree,
        private_profile_path=profile,
        repository=repository,
        issue=issue,
        role="implementer",
        worktree_identity=identity,
        model=model,
        session=session,
        session_identity_digest=canonical_sha256(session_identity),
        monotonic_deadline=monotonic_deadline,
    )
