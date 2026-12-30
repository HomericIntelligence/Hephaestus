"""Strict release models and the install-state store for the Podman adapter.

This module parses and binds locked release identities and owns the confined,
atomic install-state records. Provisioning, transactions, and CLI commands
belong to later slices.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, ClassVar, Self, cast

from hephaestus.automation.podman_machine_supervisor import (
    PodmanMachineError,
    _named_connection_matches_machine,
    validate_podman_machine_name,
)
from hephaestus.config.child_environments import read_approved_parent_env
from hephaestus.io.utils import write_secure
from hephaestus.utils.file_lock import LockUnavailableError, file_lock

CATALOG_FILENAME = "codex_adapter_release_catalog.json"
RELEASE_MANIFEST_FILENAME = "release-manifest.json"
RELEASE_CATALOG_FILENAME = "release-catalog.json"
MAX_JOURNAL_RECORDS = 64
_MAX_DOCUMENT_BYTES = 64 * 1024
_MECHANISM_RELEASE_OWNED = "release-owned"
_MECHANISM_OPERATOR_OWNED = "operator-owned-compatible"
_STATE_DIR_NAME = "state"
_LOCK_NAME = "install-state.lock"
_ACTIVE_NAME = "active.json"
_PRIOR_ACTIVE_NAME = "prior-active.json"
_JOURNAL_NAME = "journal.json"
_STATE_DIR_MODE = 0o700
_STATE_FILE_MODE = 0o600
_LOCK_POLL_SECONDS = 0.005

_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_SHA1_RE = re.compile(r"[0-9a-f]{40}\Z")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?:/[^\s]*)?\Z")
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,127}\Z")
_TEST_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:-]{0,511}\Z")
_DETAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/=-]{0,511}\Z")
_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+/:-]{0,255}\Z")


class CodexAdapterDistributionError(RuntimeError):
    """Report one fail-closed catalog, manifest, or deployment-lock failure."""


class InstallStateError(CodexAdapterDistributionError):
    """Report one fail-closed install-state failure."""


class InstallStateValidationError(InstallStateError):
    """Report an unsafe install-state path, owner, mode, or record."""


class InstallStateBusyError(InstallStateError):
    """Report that the install-state lock stayed held through its bounded wait."""


class InstallStateIntegrityError(InstallStateError):
    """Report a noncanonical or out-of-order install-state journal."""


Validator = Callable[[object, str], Any]


def _build_strict[StrictT: "_StrictModel"](model: type[StrictT], value: object) -> StrictT:
    """Build one strict model without relying on classmethod super()."""
    if not isinstance(value, Mapping) or set(value) != set(model._FIELDS):
        raise CodexAdapterDistributionError(f"{model.__name__} has an invalid field set")
    converted = {
        name: validator(value[name], f"{model.__name__}.{name}")
        for name, validator in model._FIELDS.items()
    }
    factory = cast(Callable[..., StrictT], model)
    return factory(**converted)


def _text(pattern: re.Pattern[str]) -> Validator:
    def validate(value: object, label: str) -> str:
        if not isinstance(value, str) or pattern.fullmatch(value) is None:
            raise CodexAdapterDistributionError(f"{label} is invalid")
        return value

    return validate


_TEXT = _text(_TOKEN_RE)
_URL = _text(_URL_RE)
_REF = _text(_REF_RE)
_DIGEST = _text(_DIGEST_RE)
_SHA1 = _text(_SHA1_RE)
_TEST_ID = _text(_TEST_ID_RE)


def _integer(low: int, high: int) -> Validator:
    def validate(value: object, label: str) -> int:
        if type(value) is not int or not low <= value <= high:
            raise CodexAdapterDistributionError(f"{label} is out of range")
        return value

    return validate


def _boolean(expected: bool) -> Validator:
    def validate(value: object, label: str) -> bool:
        if value is not expected:
            raise CodexAdapterDistributionError(f"{label} is invalid")
        return expected

    return validate


def _absolute_path(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise CodexAdapterDistributionError(f"{label} is invalid")
    path = Path(value)
    if value != str(path) or ".." in path.parts or any(char.isspace() for char in value):
        raise CodexAdapterDistributionError(f"{label} is invalid")
    return value


def _enum(*allowed: str) -> Validator:
    def validate(value: object, label: str) -> str:
        if not isinstance(value, str) or value not in allowed:
            raise CodexAdapterDistributionError(f"{label} is invalid")
        return value

    return validate


def _tuple_of(item_validator: Validator) -> Validator:
    def validate(value: object, label: str) -> tuple[Any, ...]:
        if not isinstance(value, list) or not value:
            raise CodexAdapterDistributionError(f"{label} is invalid")
        return tuple(item_validator(item, label) for item in value)

    return validate


def _machine_name(value: object, label: str) -> str:
    name = cast(str, _TEXT(value, label))
    try:
        validate_podman_machine_name(name)
    except PodmanMachineError as exc:
        raise CodexAdapterDistributionError(f"{label} is invalid") from exc
    return name


def _nested(model: type[_StrictModel]) -> Validator:
    def validate(value: object, label: str) -> _StrictModel:
        if not isinstance(value, Mapping):
            raise CodexAdapterDistributionError(f"{label} is invalid")
        return model.from_mapping(value)

    return validate


def _encode(value: Any) -> Any:
    if isinstance(value, _StrictModel):
        return value.to_mapping()
    if isinstance(value, tuple):
        return [_encode(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class _StrictModel:
    """Accept only an exact field set with validated values."""

    _FIELDS: ClassVar[dict[str, Validator]] = {}

    @classmethod
    def from_mapping(cls, value: object) -> Self:
        """Build one model from an exact mapping without implicit defaults."""
        return _build_strict(cls, value)

    def to_mapping(self) -> dict[str, Any]:
        """Return the canonical JSON-ready representation of this model."""
        return {field.name: _encode(getattr(self, field.name)) for field in fields(self)}


@dataclass(frozen=True, slots=True)
class PodmanRelease(_StrictModel):
    """Bind the locked Podman installer and its upstream release."""

    version: str
    installer_asset: str
    installer_sha256: str
    installer_url: str
    installation_docs_url: str
    release_url: str
    signing_identity: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "version": _TEXT,
        "installer_asset": _TEXT,
        "installer_sha256": _DIGEST,
        "installer_url": _URL,
        "installation_docs_url": _URL,
        "release_url": _URL,
        "signing_identity": _TEXT,
    }


@dataclass(frozen=True, slots=True)
class MachineImageRelease(_StrictModel):
    """Bind the locked machine image to its machine-os release identity."""

    release_repository: str
    version: str
    release_url: str
    asset: str
    sha256: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "release_repository": _REF,
        "version": _TEXT,
        "release_url": _URL,
        "asset": _TEXT,
        "sha256": _DIGEST,
    }


@dataclass(frozen=True, slots=True)
class OciRelease(_StrictModel):
    """Bind the OCI archive and its digest-pinned base image."""

    archive_asset: str
    archive_sha256: str
    base_image_ref: str
    base_image_digest: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "archive_asset": _TEXT,
        "archive_sha256": _DIGEST,
        "base_image_ref": _REF,
        "base_image_digest": _DIGEST,
    }


@dataclass(frozen=True, slots=True)
class CodexIdentity(_StrictModel):
    """Bind the locked Codex artifact and target."""

    release_tag: str
    target: str
    artifact_asset: str
    artifact_sha256: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "release_tag": _TEXT,
        "target": _TEXT,
        "artifact_asset": _TEXT,
        "artifact_sha256": _DIGEST,
    }


@dataclass(frozen=True, slots=True)
class RelayPolicy(_StrictModel):
    """Bind the allowed provider endpoints for the relay."""

    allowed_endpoints: tuple[str, ...]

    _FIELDS: ClassVar[dict[str, Validator]] = {"allowed_endpoints": _tuple_of(_URL)}


@dataclass(frozen=True, slots=True)
class ProtocolVersions(_StrictModel):
    """Bind the adapter protocol and lock versions."""

    adapter_api_version: int
    request_schema_version: int
    prepared_schema_version: int
    result_schema_version: int
    deployment_lock_version: int

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "adapter_api_version": _integer(1, 1),
        "request_schema_version": _integer(1, 1),
        "prepared_schema_version": _integer(1, 1),
        "result_schema_version": _integer(1, 1),
        "deployment_lock_version": _integer(2, 2),
    }


@dataclass(frozen=True, slots=True)
class SupportedHost(_StrictModel):
    """Bind the one supported host tuple and its macOS builds."""

    operating_system: str
    architecture: str
    provider: str
    rootless: bool
    supported_builds: tuple[str, ...]

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "operating_system": _TEXT,
        "architecture": _TEXT,
        "provider": _TEXT,
        "rootless": _boolean(True),
        "supported_builds": _tuple_of(_TEXT),
    }


@dataclass(frozen=True, slots=True)
class ResourceLimits(_StrictModel):
    """Bind the fixed machine allocation."""

    cpu_count: int
    memory_mib: int
    disk_gib: int

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "cpu_count": _integer(1, 64),
        "memory_mib": _integer(1024, 262144),
        "disk_gib": _integer(1, 4096),
    }


@dataclass(frozen=True, slots=True)
class RelatedWork(_StrictModel):
    """Record the architecture and related work that the release reconciles."""

    supersedes_adr: str
    superseded_parts: tuple[str, ...]
    related_issues: tuple[int, ...]
    related_pull_requests: tuple[int, ...]
    related_adrs: tuple[str, ...]
    host_control_service_owner: str
    host_control_record_status: str
    release_acceptance_test: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "supersedes_adr": _TEXT,
        "superseded_parts": _tuple_of(_TEXT),
        "related_issues": _tuple_of(_integer(1, 1_000_000)),
        "related_pull_requests": _tuple_of(_integer(1, 1_000_000)),
        "related_adrs": _tuple_of(_TEXT),
        "host_control_service_owner": _TEXT,
        "host_control_record_status": _TEXT,
        "release_acceptance_test": _TEST_ID,
    }


@dataclass(frozen=True, slots=True)
class ReleaseCatalog(_StrictModel):
    """Hold the tracked release catalog with all locked identities."""

    schema_version: int
    podman: PodmanRelease
    machine_image: MachineImageRelease
    oci: OciRelease
    codex: CodexIdentity
    relay: RelayPolicy
    protocol: ProtocolVersions
    host: SupportedHost
    resources: ResourceLimits
    related_work: RelatedWork

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "schema_version": _integer(1, 1),
        "podman": _nested(PodmanRelease),
        "machine_image": _nested(MachineImageRelease),
        "oci": _nested(OciRelease),
        "codex": _nested(CodexIdentity),
        "relay": _nested(RelayPolicy),
        "protocol": _nested(ProtocolVersions),
        "host": _nested(SupportedHost),
        "resources": _nested(ResourceLimits),
        "related_work": _nested(RelatedWork),
    }


@dataclass(frozen=True, slots=True)
class ManifestSignature(_StrictModel):
    """Bind the release signature and its offline verification material."""

    signer_identity: str
    bundle_sha256: str
    trusted_root_sha256: str
    rekor_log_index: int

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "signer_identity": _TEXT,
        "bundle_sha256": _DIGEST,
        "trusted_root_sha256": _DIGEST,
        "rekor_log_index": _integer(0, 2**63 - 1),
    }


@dataclass(frozen=True, slots=True)
class ReleaseManifest(_StrictModel):
    """Bind one signed release to the catalog and every released artifact."""

    schema_version: int
    release_id: str
    source_revision: str
    catalog_sha256: str
    adapter_wheel_asset: str
    adapter_wheel_sha256: str
    oci_archive_asset: str
    oci_archive_sha256: str
    sbom_asset: str
    sbom_sha256: str
    provenance_asset: str
    provenance_sha256: str
    checksums_asset: str
    checksums_sha256: str
    podman_installer_sha256: str
    machine_image_sha256: str
    oci_base_image_digest: str
    codex_artifact_sha256: str
    relay_policy_sha256: str
    host: SupportedHost
    resources: ResourceLimits
    signature: ManifestSignature

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "schema_version": _integer(1, 1),
        "release_id": _TEXT,
        "source_revision": _SHA1,
        "catalog_sha256": _DIGEST,
        "adapter_wheel_asset": _TEXT,
        "adapter_wheel_sha256": _DIGEST,
        "oci_archive_asset": _TEXT,
        "oci_archive_sha256": _DIGEST,
        "sbom_asset": _TEXT,
        "sbom_sha256": _DIGEST,
        "provenance_asset": _TEXT,
        "provenance_sha256": _DIGEST,
        "checksums_asset": _TEXT,
        "checksums_sha256": _DIGEST,
        "podman_installer_sha256": _DIGEST,
        "machine_image_sha256": _DIGEST,
        "oci_base_image_digest": _DIGEST,
        "codex_artifact_sha256": _DIGEST,
        "relay_policy_sha256": _DIGEST,
        "host": _nested(SupportedHost),
        "resources": _nested(ResourceLimits),
        "signature": _nested(ManifestSignature),
    }


@dataclass(frozen=True, slots=True)
class DeploymentLockV2(_StrictModel):
    """Bind one verified deployment to the signed release and install state."""

    schema_version: int
    release_manifest_sha256: str
    release_catalog_sha256: str
    release_id: str
    podman_version: str
    podman_executable_path: str
    podman_executable_sha256: str
    podman_package_receipt: str
    podman_signing_identity: str
    podman_ownership: str
    install_state_path: str
    install_state_sha256: str
    install_root: str
    machine_name: str
    machine_provider: str
    machine_rootful: bool
    machine_connection_changed: bool
    machine_image_asset: str
    machine_image_sha256: str
    machine_os_release: str
    machine_os_repository: str
    oci_archive_path: str
    oci_archive_sha256: str
    oci_loaded_digest: str
    oci_base_image_digest: str
    relay_policy_sha256: str
    codex_release_tag: str
    codex_artifact_sha256: str
    adapter_wheel_path: str
    adapter_wheel_sha256: str
    host: SupportedHost
    resources: ResourceLimits
    protocol: ProtocolVersions

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "schema_version": _integer(2, 2),
        "release_manifest_sha256": _DIGEST,
        "release_catalog_sha256": _DIGEST,
        "release_id": _TEXT,
        "podman_version": _TEXT,
        "podman_executable_path": _absolute_path,
        "podman_executable_sha256": _DIGEST,
        "podman_package_receipt": _TEXT,
        "podman_signing_identity": _TEXT,
        "podman_ownership": _enum(_MECHANISM_RELEASE_OWNED, _MECHANISM_OPERATOR_OWNED),
        "install_state_path": _absolute_path,
        "install_state_sha256": _DIGEST,
        "install_root": _absolute_path,
        "machine_name": _machine_name,
        "machine_provider": _TEXT,
        "machine_rootful": _boolean(False),
        "machine_connection_changed": _boolean(False),
        "machine_image_asset": _TEXT,
        "machine_image_sha256": _DIGEST,
        "machine_os_release": _TEXT,
        "machine_os_repository": _REF,
        "oci_archive_path": _absolute_path,
        "oci_archive_sha256": _DIGEST,
        "oci_loaded_digest": _DIGEST,
        "oci_base_image_digest": _DIGEST,
        "relay_policy_sha256": _DIGEST,
        "codex_release_tag": _TEXT,
        "codex_artifact_sha256": _DIGEST,
        "adapter_wheel_path": _absolute_path,
        "adapter_wheel_sha256": _DIGEST,
        "host": _nested(SupportedHost),
        "resources": _nested(ResourceLimits),
        "protocol": _nested(ProtocolVersions),
    }


def canonical_json(value: object) -> bytes:
    """Serialize one document in the canonical form used for digests."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )


def _mapping_digest(value: _StrictModel) -> str:
    return hashlib.sha256(canonical_json(value.to_mapping())).hexdigest()


def _parse_canonical_value(data: bytes) -> Any:
    """Parse one bounded document only when its bytes are canonical JSON."""
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > _MAX_DOCUMENT_BYTES:
        raise CodexAdapterDistributionError("document exceeds the size limit")
    try:
        decoded = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CodexAdapterDistributionError("document is not valid JSON") from exc
    if canonical_json(decoded) != bytes(data):
        raise CodexAdapterDistributionError("document is not canonical JSON")
    return decoded


def _parse_canonical(data: bytes) -> dict[str, Any]:
    decoded = _parse_canonical_value(data)
    if not isinstance(decoded, dict):
        raise CodexAdapterDistributionError("document is not a JSON object")
    return decoded


def load_release_catalog(path: Path | None = None) -> ReleaseCatalog:
    """Read and strictly parse the tracked release catalog."""
    target = path if path is not None else Path(__file__).with_name(CATALOG_FILENAME)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise CodexAdapterDistributionError("release catalog is not readable") from exc
    return ReleaseCatalog.from_mapping(_parse_canonical(data))


def parse_release_manifest(data: bytes) -> ReleaseManifest:
    """Parse only one canonical signed release manifest."""
    return ReleaseManifest.from_mapping(_parse_canonical(data))


def parse_deployment_lock_v2(data: bytes) -> DeploymentLockV2:
    """Parse only one canonical version 2 deployment lock."""
    return DeploymentLockV2.from_mapping(_parse_canonical(data))


def validate_manifest_against_catalog(manifest: ReleaseManifest, catalog: ReleaseCatalog) -> None:
    """Reject a manifest that does not bind the exact locked catalog values."""
    if manifest.catalog_sha256 != _mapping_digest(catalog):
        raise CodexAdapterDistributionError("release manifest does not bind the release catalog")
    bound_pairs = (
        (manifest.podman_installer_sha256, catalog.podman.installer_sha256),
        (manifest.machine_image_sha256, catalog.machine_image.sha256),
        (manifest.oci_archive_sha256, catalog.oci.archive_sha256),
        (manifest.oci_base_image_digest, catalog.oci.base_image_digest),
        (manifest.codex_artifact_sha256, catalog.codex.artifact_sha256),
        (manifest.relay_policy_sha256, _mapping_digest(catalog.relay)),
    )
    if any(left != right for left, right in bound_pairs):
        raise CodexAdapterDistributionError("release manifest identity does not match the catalog")
    if manifest.host != catalog.host or manifest.resources != catalog.resources:
        raise CodexAdapterDistributionError("release manifest host or resources do not match")


def validate_lock_against_release(
    lock: DeploymentLockV2, manifest: ReleaseManifest, catalog: ReleaseCatalog
) -> None:
    """Reject a lock that does not bind the verified release and install state."""
    if lock.release_manifest_sha256 != _mapping_digest(
        manifest
    ) or lock.release_catalog_sha256 != _mapping_digest(catalog):
        raise CodexAdapterDistributionError("deployment lock does not bind the release")
    if lock.release_id != manifest.release_id or lock.machine_name != (
        f"hephaestus-isolation-{lock.release_manifest_sha256}"
    ):
        raise CodexAdapterDistributionError("deployment lock machine is not release-bound")
    bound_pairs = (
        (lock.podman_version, catalog.podman.version),
        (lock.podman_signing_identity, catalog.podman.signing_identity),
        (lock.machine_image_asset, catalog.machine_image.asset),
        (lock.machine_image_sha256, catalog.machine_image.sha256),
        (lock.machine_os_release, catalog.machine_image.version),
        (lock.machine_os_repository, catalog.machine_image.release_repository),
        (lock.oci_archive_sha256, manifest.oci_archive_sha256),
        (lock.oci_base_image_digest, catalog.oci.base_image_digest),
        (lock.codex_release_tag, catalog.codex.release_tag),
        (lock.codex_artifact_sha256, manifest.codex_artifact_sha256),
        (lock.relay_policy_sha256, manifest.relay_policy_sha256),
        (lock.adapter_wheel_sha256, manifest.adapter_wheel_sha256),
    )
    if any(left != right for left, right in bound_pairs):
        raise CodexAdapterDistributionError("deployment lock identity is not release-bound")
    if (
        lock.host != catalog.host
        or lock.resources != catalog.resources
        or lock.protocol != catalog.protocol
    ):
        raise CodexAdapterDistributionError(
            "deployment lock host, resources, or protocol do not match"
        )


@dataclass(frozen=True, slots=True)
class InstallStateRecord(_StrictModel):
    """Bind one installed deployment to its signed release and machine."""

    schema_version: int
    release_id: str
    release_manifest_sha256: str
    machine_name: str
    podman_ownership: str
    release_directory: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "schema_version": _integer(1, 1),
        "release_id": _TEXT,
        "release_manifest_sha256": _DIGEST,
        "machine_name": _machine_name,
        "podman_ownership": _enum(_MECHANISM_RELEASE_OWNED, _MECHANISM_OPERATOR_OWNED),
        "release_directory": _absolute_path,
    }

    @classmethod
    def from_mapping(cls, value: object) -> Self:
        """Build one install-state record with an install-state error."""
        try:
            return _build_strict(cls, value)
        except CodexAdapterDistributionError as exc:
            raise InstallStateValidationError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class JournalRecord(_StrictModel):
    """Record one bounded transaction phase in the install journal."""

    sequence: int
    phase: str
    detail: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "sequence": _integer(0, 2**31 - 1),
        "phase": _TEXT,
        "detail": _text(_DETAIL_RE),
    }


@dataclass(frozen=True, slots=True)
class InstallStateDiagnostic:
    """Describe the observed install state without changing it."""

    root: str
    state_dir_present: bool
    active_present: bool
    prior_active_present: bool
    journal_present: bool
    lock_present: bool
    degraded: bool
    reasons: tuple[str, ...]


class InstallStateStore:
    """Own the confined, atomic install-state files under one install root."""

    def __init__(
        self,
        root: Path,
        *,
        uid: int | None = None,
        lock_timeout_seconds: float = 0.25,
    ) -> None:
        """Bind the store to one install root and an optional bounded lock wait."""
        self.root = Path(root)
        self._uid = os.getuid() if uid is None else uid
        if lock_timeout_seconds < 0 or lock_timeout_seconds > 60:
            raise InstallStateValidationError("lock timeout is out of range")
        self._lock_timeout_seconds = lock_timeout_seconds

    @property
    def state_dir(self) -> Path:
        """Return the owner-only state directory."""
        return self.root / _STATE_DIR_NAME

    @property
    def lock_path(self) -> Path:
        """Return the stable exclusive-lock sentinel."""
        return self.root / _LOCK_NAME

    @property
    def active_path(self) -> Path:
        """Return the active deployment record path."""
        return self.state_dir / _ACTIVE_NAME

    @property
    def prior_active_path(self) -> Path:
        """Return the retained predecessor record path."""
        return self.state_dir / _PRIOR_ACTIVE_NAME

    @property
    def journal_path(self) -> Path:
        """Return the canonical transaction journal path."""
        return self.state_dir / _JOURNAL_NAME

    def paths(self) -> tuple[Path, ...]:
        """Return every path that the store reads or writes."""
        return (
            self.lock_path,
            self.state_dir,
            self.active_path,
            self.prior_active_path,
            self.journal_path,
        )

    def _validate_file(self, path: Path) -> None:
        metadata = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != self._uid
            or stat.S_IMODE(metadata.st_mode) != _STATE_FILE_MODE
        ):
            raise InstallStateValidationError(
                f"install-state file has an unsafe owner or mode: {path}"
            )

    def _validate_root(self) -> Path:
        """Require an owner-only real directory as the install root."""
        if self.root.is_symlink() or not self.root.is_dir():
            raise InstallStateValidationError("install root is not a real directory")
        metadata = self.root.stat()
        if metadata.st_uid != self._uid or stat.S_IMODE(metadata.st_mode) != _STATE_DIR_MODE:
            raise InstallStateValidationError("install root has an unsafe owner or mode")
        try:
            return self.root.resolve(strict=True)
        except OSError as exc:
            raise InstallStateValidationError("install root cannot be resolved") from exc

    def _validate_containment(self, root_resolved: Path) -> None:
        """Require every managed path to stay inside the install root."""
        for candidate in self.paths():
            if candidate.is_symlink():
                raise InstallStateValidationError(
                    f"refusing symlinked install-state path: {candidate}"
                )
            try:
                resolved = candidate.resolve(strict=False)
            except OSError as exc:
                raise InstallStateValidationError(
                    f"cannot resolve install-state path: {candidate}"
                ) from exc
            if not resolved.is_relative_to(root_resolved):
                raise InstallStateValidationError(
                    f"install-state path escapes the install root: {candidate}"
                )

    def _validate_directories(self) -> None:
        """Require owner-only mode on the state directory when it exists."""
        if not self.state_dir.exists():
            return
        if not self.state_dir.is_dir():
            raise InstallStateValidationError("install-state directory is not a directory")
        metadata = self.state_dir.stat()
        if metadata.st_uid != self._uid or stat.S_IMODE(metadata.st_mode) != _STATE_DIR_MODE:
            raise InstallStateValidationError("install-state directory has an unsafe owner or mode")

    def _validate_existing_files(self) -> None:
        """Require owner-only mode on every state file that exists."""
        for path in (
            self.lock_path,
            self.active_path,
            self.prior_active_path,
            self.journal_path,
        ):
            if path.exists():
                self._validate_file(path)

    def _validate_paths(self) -> None:
        """Reject symlink escapes and unsafe owners or modes on every path."""
        root_resolved = self._validate_root()
        self._validate_containment(root_resolved)
        self._validate_directories()
        self._validate_existing_files()

    def _ensure_state_dir(self) -> None:
        """Create the state directory with owner-only mode when it is absent."""
        # Validate before any mutation so a symlinked root cannot redirect the create.
        self._validate_paths()
        if self.state_dir.is_symlink():
            raise InstallStateValidationError("install-state directory is a symlink")
        if self.state_dir.exists():
            self._validate_paths()
            return
        # A directory fd keeps the create relative to the validated root even if
        # the path is replaced between validation and creation.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            root_fd = os.open(self.root, flags)
        except OSError as exc:
            raise InstallStateValidationError(f"install root cannot be opened: {exc}") from exc
        try:
            try:
                os.mkdir(_STATE_DIR_NAME, _STATE_DIR_MODE, dir_fd=root_fd)
            except FileExistsError:
                pass
            else:
                os.chmod(_STATE_DIR_NAME, _STATE_DIR_MODE, dir_fd=root_fd)
        finally:
            os.close(root_fd)
        self._validate_paths()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the exclusive lock with a bounded wait and a clear busy error."""
        self._validate_paths()
        deadline = time.monotonic() + self._lock_timeout_seconds
        lock: Any = None
        while lock is None:
            try:
                candidate = file_lock(self.lock_path, blocking=False, require_exclusive=True)
                candidate.__enter__()
                lock = candidate
            except LockUnavailableError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise InstallStateBusyError("install state is busy; retry later") from exc
                time.sleep(min(_LOCK_POLL_SECONDS, remaining))
            except (OSError, RuntimeError) as exc:
                raise InstallStateValidationError(f"cannot lock install state: {exc}") from exc
        try:
            self._validate_paths()
            yield
        finally:
            lock.__exit__(None, None, None)

    def initialize(self) -> None:
        """Create and validate the owner-only state directory."""
        self._ensure_state_dir()
        with self._locked():
            return

    def _read_bytes(self, path: Path) -> bytes | None:
        """Read one no-follow state file, returning None when it is absent."""
        if not path.exists():
            return None
        self._validate_file(path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            raw_fd = os.open(path, flags)
        except OSError as exc:
            raise InstallStateValidationError(f"cannot open install-state file: {path}") from exc
        try:
            handle = os.fdopen(raw_fd, "rb")
        except OSError as exc:
            os.close(raw_fd)
            raise InstallStateValidationError(f"cannot open install-state file: {path}") from exc
        with handle:
            data = handle.read(_MAX_DOCUMENT_BYTES + 1)
        if len(data) > _MAX_DOCUMENT_BYTES:
            raise InstallStateValidationError("install-state file exceeds the size limit")
        return data

    def _read_record(self, path: Path) -> InstallStateRecord | None:
        data = self._read_bytes(path)
        if data is None:
            return None
        try:
            decoded = _parse_canonical(data)
            return InstallStateRecord.from_mapping(decoded)
        except InstallStateValidationError:
            raise
        except CodexAdapterDistributionError as exc:
            raise InstallStateValidationError("install-state record is not canonical") from exc

    def _write_bytes(self, path: Path, data: bytes) -> None:
        """Replace one state file atomically through a restricted temporary file."""
        write_secure(path, data.decode("utf-8"), permissions=_STATE_FILE_MODE)

    def _write_record(self, path: Path, record: InstallStateRecord) -> None:
        self._write_bytes(path, canonical_json(record.to_mapping()))

    def _read_journal_unlocked(self) -> tuple[JournalRecord, ...]:
        data = self._read_bytes(self.journal_path)
        if data is None:
            return ()
        try:
            decoded = _parse_canonical_value(data)
            if not isinstance(decoded, list):
                raise CodexAdapterDistributionError("install-state journal is not an array")
            if len(decoded) > MAX_JOURNAL_RECORDS:
                raise InstallStateIntegrityError("install-state journal exceeds its record bound")
            entries = tuple(JournalRecord.from_mapping(item) for item in decoded)
        except InstallStateIntegrityError:
            raise
        except CodexAdapterDistributionError as exc:
            raise InstallStateIntegrityError("install-state journal is invalid") from exc
        for expected, entry in enumerate(entries):
            if entry.sequence != expected:
                raise InstallStateIntegrityError("install-state journal is out of order")
        return entries

    def _append_journal_unlocked(self, phase: str, detail: str) -> None:
        entries = self._read_journal_unlocked()
        if len(entries) >= MAX_JOURNAL_RECORDS:
            raise InstallStateIntegrityError("install-state journal is full")
        try:
            entry = JournalRecord.from_mapping(
                {"sequence": len(entries), "phase": phase, "detail": detail}
            )
        except CodexAdapterDistributionError as exc:
            raise InstallStateValidationError("invalid journal entry") from exc
        records = [*(item.to_mapping() for item in entries), entry.to_mapping()]
        encoded = canonical_json(records)
        if len(encoded) > _MAX_DOCUMENT_BYTES:
            raise InstallStateIntegrityError("install-state journal exceeds its byte bound")
        self._write_bytes(self.journal_path, encoded)

    def load_active(self) -> InstallStateRecord | None:
        """Read the active record, or None when no deployment is active."""
        with self._locked():
            return self._read_record(self.active_path)

    def load_prior_active(self) -> InstallStateRecord | None:
        """Read the retained predecessor that recovery can restore."""
        with self._locked():
            return self._read_record(self.prior_active_path)

    def write_active(self, record: InstallStateRecord) -> None:
        """Retain the prior record, atomically activate one record, and journal it."""
        self._ensure_state_dir()
        with self._locked():
            prior = self._read_record(self.active_path)
            if prior is not None:
                self._write_record(self.prior_active_path, prior)
            self._write_record(self.active_path, record)
            self._append_journal_unlocked("active", record.release_id)

    def append_journal(self, phase: str, detail: str) -> None:
        """Append one bounded, ordered transaction phase to the journal."""
        self._ensure_state_dir()
        with self._locked():
            self._append_journal_unlocked(phase, detail)

    def read_journal(self) -> tuple[JournalRecord, ...]:
        """Read the validated, ordered transaction journal."""
        with self._locked():
            return self._read_journal_unlocked()

    def _inspect_file(
        self, path: Path, prefix: str, reasons: list[str], *, parse: bool = False
    ) -> bool:
        """Inspect one file by lstat without changing it."""
        if path.is_symlink():
            reasons.append(f"{prefix}_symlink")
            return True
        if not path.exists():
            return False
        try:
            metadata = path.lstat()
        except OSError:
            reasons.append(f"{prefix}_unreadable")
            return True
        if not stat.S_ISREG(metadata.st_mode):
            reasons.append(f"{prefix}_not_regular")
            return True
        if metadata.st_uid != self._uid:
            reasons.append(f"{prefix}_owner")
        if stat.S_IMODE(metadata.st_mode) != _STATE_FILE_MODE:
            reasons.append(f"{prefix}_mode")
        if parse:
            try:
                self._read_record(path)
            except (CodexAdapterDistributionError, OSError):
                reasons.append(f"{prefix}_invalid")
        return True

    def _diagnose_directories(self, reasons: list[str]) -> bool:
        """Record the observed owner, mode, and type of both directories."""
        if self.root.is_symlink():
            reasons.append("root_symlink")
        elif not self.root.is_dir():
            reasons.append("root_missing")
        else:
            metadata = self.root.stat()
            if metadata.st_uid != self._uid:
                reasons.append("root_owner")
            if stat.S_IMODE(metadata.st_mode) != _STATE_DIR_MODE:
                reasons.append("root_mode")

        if self.state_dir.is_symlink():
            reasons.append("state_dir_symlink")
            return False
        if not self.state_dir.exists():
            return False
        if not self.state_dir.is_dir():
            reasons.append("state_dir_not_directory")
            return True
        metadata = self.state_dir.stat()
        if metadata.st_uid != self._uid:
            reasons.append("state_dir_owner")
        if stat.S_IMODE(metadata.st_mode) != _STATE_DIR_MODE:
            reasons.append("state_dir_mode")
        return True

    def diagnose(self) -> InstallStateDiagnostic:
        """Report the observed state and its degraded reasons without mutation."""
        reasons: list[str] = []
        state_dir_present = self._diagnose_directories(reasons)

        active_present = self._inspect_file(self.active_path, "active", reasons, parse=True)
        prior_present = self._inspect_file(
            self.prior_active_path, "prior_active", reasons, parse=True
        )
        journal_present = self._inspect_file(self.journal_path, "journal", reasons)
        lock_present = self._inspect_file(self.lock_path, "lock", reasons)
        if journal_present:
            try:
                self._read_journal_unlocked()
            except (CodexAdapterDistributionError, OSError):
                reasons.append("journal_invalid")
        if prior_present and not active_present:
            reasons.append("prior_without_active")

        return InstallStateDiagnostic(
            root=str(self.root),
            state_dir_present=state_dir_present,
            active_present=active_present,
            prior_active_present=prior_present,
            journal_present=journal_present,
            lock_present=lock_present,
            degraded=bool(reasons),
            reasons=tuple(dict.fromkeys(reasons)),
        )


class PodmanProvisioningError(CodexAdapterDistributionError):
    """Report one fail-closed Podman provisioning or recovery failure."""


OWNERSHIP_ABSENT = "absent"
OWNERSHIP_RELEASE_OWNED = _MECHANISM_RELEASE_OWNED
OWNERSHIP_OPERATOR_COMPATIBLE = _MECHANISM_OPERATOR_OWNED
OWNERSHIP_OPERATOR_INCOMPATIBLE = "operator-owned-incompatible"

_PODMAN_PACKAGE_ID = "io.podman.podman"
_SUDO = "/usr/bin/sudo"
_INSTALLER = "/usr/sbin/installer"
_PKGUTIL = "/usr/sbin/pkgutil"
_CODESIGN = "/usr/bin/codesign"
_IDENTITY = _text(_IDENTITY_RE)

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]
FileHasher = Callable[[Path], str]
FileReader = Callable[[Path], bytes]
FileWriter = Callable[[Path, bytes], None]
FileCopier = Callable[[Path, Path], None]
PathExistence = Callable[[Path], bool]
PathRemover = Callable[[Path], None]
DirectoryCreator = Callable[[Path], None]


@dataclass(frozen=True, slots=True)
class PodmanSeams:
    """Hold every subprocess and filesystem seam used during provisioning."""

    run: CommandRunner
    file_sha256: FileHasher
    read_bytes: FileReader
    exists: PathExistence
    write_bytes: FileWriter
    remove: PathRemover
    copy_file: FileCopier
    make_directory: DirectoryCreator


def _run_host_command(command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run one bounded noninteractive host command through the approved environment."""
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=read_approved_parent_env(),
    )


def _hash_file(path: Path) -> str:
    """Return the SHA-256 digest of one file in bounded read chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_marker(path: Path, data: bytes) -> None:
    """Replace one marker file atomically with owner-only permissions."""
    write_secure(path, data.decode("utf-8"), permissions=0o600)


def _remove_candidate_path(path: Path) -> None:
    """Remove one recorded candidate file or directory without following links."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        raise PodmanProvisioningError(f"candidate path cannot be removed: {path}")


def _copy_release_asset(source: Path, destination: Path) -> None:
    """Copy one verified release asset without loading a large image into memory."""
    shutil.copyfile(source, destination)
    destination.chmod(0o600)


def _make_release_directory(path: Path) -> None:
    """Create one owner-only staging directory and any absent parents."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def default_podman_seams() -> PodmanSeams:
    """Return the real host seams for production provisioning."""
    return PodmanSeams(
        run=_run_host_command,
        file_sha256=_hash_file,
        read_bytes=lambda path: path.read_bytes(),
        exists=lambda path: path.exists(),
        write_bytes=_write_marker,
        remove=_remove_candidate_path,
        copy_file=_copy_release_asset,
        make_directory=_make_release_directory,
    )


@dataclass(frozen=True, slots=True)
class PackageReceipt(_StrictModel):
    """Record the verified locked installer package."""

    package_id: str
    version: str
    signing_identity: str
    installer_sha256: str

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "package_id": _TEXT,
        "version": _TEXT,
        "signing_identity": _IDENTITY,
        "installer_sha256": _DIGEST,
    }


@dataclass(frozen=True, slots=True)
class AdapterPackageMarker(_StrictModel):
    """Record the release that owns an adapter-installed Podman package."""

    release_manifest_sha256: str
    package_receipt: PackageReceipt

    _FIELDS: ClassVar[dict[str, Validator]] = {
        "release_manifest_sha256": _DIGEST,
        "package_receipt": _nested(PackageReceipt),
    }


@dataclass(frozen=True, slots=True)
class PodmanPaths:
    """Hold the host paths that provisioning reads or writes."""

    executable: Path
    package_receipt: Path
    adapter_marker: Path
    machine_image: Path


def podman_paths(install_root: Path, machine_image_asset: str) -> PodmanPaths:
    """Return the production Podman paths for one install root."""
    if _TOKEN_RE.fullmatch(machine_image_asset) is None:
        raise PodmanProvisioningError("machine image asset is invalid")
    root = Path(install_root)
    return PodmanPaths(
        executable=Path("/usr/local/bin/podman"),
        package_receipt=Path(f"/var/db/receipts/{_PODMAN_PACKAGE_ID}.bom"),
        adapter_marker=root / "state" / "podman-package.json",
        machine_image=root / "images" / machine_image_asset,
    )


@dataclass(frozen=True, slots=True)
class PodmanObservation:
    """Hold the observed Podman facts gathered through the host seams."""

    executable_present: bool = False
    receipt_present: bool = False
    version: str = ""
    signing_identity: str = ""
    adapter_release_digest: str | None = None
    active_ownership: str | None = None


def _require_success(
    result: subprocess.CompletedProcess[str], message: str
) -> subprocess.CompletedProcess[str]:
    """Reject one failed host command with bounded diagnostic output."""
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:512]
        raise PodmanProvisioningError(f"{message}: {detail}")
    return result


def _decode_documents(stdout: str) -> list[dict[str, Any]]:
    """Parse one bounded JSON array of Podman inspection documents."""
    try:
        decoded = json.loads(stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PodmanProvisioningError("Podman returned invalid JSON") from exc
    if not isinstance(decoded, list) or not all(isinstance(item, dict) for item in decoded):
        raise PodmanProvisioningError("Podman returned invalid JSON documents")
    return decoded


def _signing_identity(output: str) -> str:
    """Extract one code-signing identity from bounded command output."""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Authority="):
            return stripped.split("=", 1)[1].strip()
        marker = "Developer ID Installer:"
        if marker in stripped:
            return stripped.split(marker, 1)[1].strip()
    raise PodmanProvisioningError("installer signing identity is absent")


def _normalize_version(output: str) -> str:
    """Normalize Podman version output to the locked release form."""
    value = output.strip()
    prefix = "podman version "
    if value.lower().startswith(prefix):
        value = value[len(prefix) :].strip()
    if value and not value.startswith("v"):
        value = f"v{value}"
    return value


def verify_installer_package(
    package_path: Path,
    catalog: ReleaseCatalog,
    seams: PodmanSeams,
    *,
    timeout: float = 30.0,
) -> PackageReceipt:
    """Verify the locked installer digest and identity before any installation."""
    if not seams.exists(package_path):
        raise PodmanProvisioningError("installer package is absent")
    digest = seams.file_sha256(package_path)
    if digest != catalog.podman.installer_sha256:
        raise PodmanProvisioningError("installer package digest does not match the locked release")
    result = seams.run([_PKGUTIL, "--check-signature", str(package_path)], timeout)
    _require_success(result, "installer signature check failed")
    identity = _signing_identity("\n".join((result.stdout, result.stderr)))
    if identity != catalog.podman.signing_identity:
        raise PodmanProvisioningError(
            "installer signing identity does not match the locked release"
        )
    return PackageReceipt(
        package_id=_PODMAN_PACKAGE_ID,
        version=catalog.podman.version,
        signing_identity=identity,
        installer_sha256=digest,
    )


def install_locked_package(
    package_path: Path,
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    marker_path: Path,
    *,
    timeout: float = 300.0,
) -> PackageReceipt:
    """Install one verified locked package and record its release ownership."""
    receipt = verify_installer_package(package_path, catalog, seams, timeout=min(timeout, 30.0))
    command = [_SUDO, _INSTALLER, "-pkg", str(package_path), "-target", "/"]
    _require_success(seams.run(command, timeout), "privileged Podman installation failed")
    marker = AdapterPackageMarker(
        release_manifest_sha256=_mapping_digest(manifest),
        package_receipt=receipt,
    )
    install_state.append_journal("package-marker-before", receipt.package_id)
    seams.write_bytes(marker_path, canonical_json(marker.to_mapping()))
    install_state.append_journal("podman-package-installed", receipt.package_id)
    return receipt


def observe_podman_state(
    paths: PodmanPaths,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    *,
    timeout: float = 30.0,
) -> PodmanObservation:
    """Gather Podman facts through the injected seams without changing state."""
    executable_present = seams.exists(paths.executable)
    receipt_present = seams.exists(paths.package_receipt)
    version = ""
    identity = ""
    if executable_present or receipt_present:
        version_output = _require_success(
            seams.run(["podman", "--version"], timeout), "Podman version failed"
        )
        version = _normalize_version(version_output.stdout)
        signed = seams.run([_CODESIGN, "-dv", "--verbose=4", str(paths.executable)], timeout)
        identity = _signing_identity("\n".join((signed.stdout, signed.stderr)))
    release_digest: str | None = None
    if seams.exists(paths.adapter_marker):
        try:
            marker = AdapterPackageMarker.from_mapping(
                _parse_canonical(seams.read_bytes(paths.adapter_marker))
            )
        except CodexAdapterDistributionError as exc:
            raise PodmanProvisioningError("adapter Podman marker is invalid") from exc
        release_digest = marker.release_manifest_sha256
    active = install_state.load_active()
    return PodmanObservation(
        executable_present=executable_present,
        receipt_present=receipt_present,
        version=version,
        signing_identity=identity,
        adapter_release_digest=release_digest,
        active_ownership=active.podman_ownership if active is not None else None,
    )


def classify_podman_ownership(
    observation: PodmanObservation,
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
) -> str:
    """Classify existing Podman state into one of four ownership classes."""
    if not observation.executable_present and not observation.receipt_present:
        return OWNERSHIP_ABSENT
    if observation.executable_present != observation.receipt_present:
        raise PodmanProvisioningError("Podman state is ambiguous")
    expected = _mapping_digest(manifest)
    if observation.adapter_release_digest is not None:
        if observation.active_ownership != OWNERSHIP_RELEASE_OWNED:
            raise PodmanProvisioningError(
                "adapter Podman ownership does not match the active release"
            )
        # A different digest is a supported upgrade of a release-owned package.
        if observation.adapter_release_digest != expected:
            return OWNERSHIP_RELEASE_OWNED
        return OWNERSHIP_RELEASE_OWNED
    if (
        observation.version == catalog.podman.version
        and observation.signing_identity == catalog.podman.signing_identity
    ):
        return OWNERSHIP_OPERATOR_COMPATIBLE
    return OWNERSHIP_OPERATOR_INCOMPATIBLE


def _require_no_operator_home_mount(document: Mapping[str, Any], operator_home: Path) -> None:
    """Reject any mount of the operator home in a machine inspection document."""
    if "Mounts" not in document:
        raise PodmanProvisioningError("candidate machine mounts are absent")
    mounts = document["Mounts"]
    if not isinstance(mounts, list):
        raise PodmanProvisioningError("candidate machine mounts are invalid")
    home = Path(operator_home)
    for mount in mounts:
        if not isinstance(mount, dict) or not isinstance(mount.get("Source"), str):
            raise PodmanProvisioningError("candidate machine mount is invalid")
        source = Path(mount["Source"])
        if source == home or source.is_relative_to(home):
            raise PodmanProvisioningError("candidate machine mounts the operator home")


def create_candidate_machine(
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    paths: PodmanPaths,
    seams: PodmanSeams,
    operator_home: Path,
    *,
    timeout: float = 120.0,
) -> str:
    """Create one uniquely named rootless AppleHV candidate machine."""
    name = f"hephaestus-isolation-{_mapping_digest(manifest)}"
    try:
        validate_podman_machine_name(name)
    except PodmanMachineError as exc:
        raise PodmanProvisioningError("candidate machine name is invalid") from exc
    machines = _decode_documents(
        _require_success(
            seams.run(["podman", "machine", "list", "--format", "json"], timeout),
            "Podman machine list failed",
        ).stdout
    )
    if any(machine.get("Name") == name for machine in machines):
        raise PodmanProvisioningError("candidate machine already exists")
    resources = catalog.resources
    command = [
        "podman",
        "machine",
        "init",
        name,
        "--provider",
        catalog.host.provider,
        "--rootful=false",
        "--update-connection=false",
        "--cpus",
        str(resources.cpu_count),
        "--memory",
        str(resources.memory_mib),
        "--disk-size",
        str(resources.disk_gib),
        "--image-path",
        str(paths.machine_image),
    ]
    _require_success(seams.run(command, timeout), "candidate machine creation failed")
    inspected = _decode_documents(
        _require_success(
            seams.run(["podman", "machine", "inspect", name, "--format", "json"], timeout),
            "candidate machine inspection failed",
        ).stdout
    )
    if len(inspected) != 1:
        raise PodmanProvisioningError("candidate machine inspection is not unique")
    document = inspected[0]
    if str(document.get("VMType", "")).lower() != catalog.host.provider:
        raise PodmanProvisioningError("candidate machine provider is not AppleHV")
    if document.get("Rootful") is not False:
        raise PodmanProvisioningError("candidate machine is not rootless")
    _require_no_operator_home_mount(document, operator_home)
    connections = _decode_documents(
        _require_success(
            seams.run(["podman", "system", "connection", "list", "--format", "json"], timeout),
            "Podman connection list failed",
        ).stdout
    )
    for connection in connections:
        if connection.get("Default") is True and _named_connection_matches_machine(
            document, connection
        ):
            raise PodmanProvisioningError(
                "candidate machine changed the operator default connection"
            )
    return name


def remove_incomplete_candidate(
    candidate_name: str,
    candidate_paths: tuple[Path, ...],
    install_root: Path,
    manifest: ReleaseManifest | None,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    *,
    timeout: float = 120.0,
) -> bool:
    """Remove one incomplete candidate without changing the prior deployment."""
    expected = (
        f"hephaestus-isolation-{_mapping_digest(manifest)}"
        if manifest is not None
        else candidate_name
    )
    if candidate_name != expected:
        raise PodmanProvisioningError(
            "refusing to remove a machine that is not this release candidate"
        )
    try:
        validate_podman_machine_name(candidate_name)
    except PodmanMachineError as exc:
        raise PodmanProvisioningError("candidate machine name is invalid") from exc
    root_resolved = Path(install_root).resolve()
    for candidate in candidate_paths:
        resolved = candidate.resolve(strict=False)
        if (
            candidate.is_symlink()
            or ".." in candidate.parts
            or not resolved.is_relative_to(root_resolved)
        ):
            raise PodmanProvisioningError("candidate path escapes the install root")
    prior = install_state.load_active()
    install_state.append_journal("candidate-cleanup", candidate_name)
    machines = _decode_documents(
        _require_success(
            seams.run(["podman", "machine", "list", "--format", "json"], timeout),
            "Podman machine list failed",
        ).stdout
    )
    removed = any(machine.get("Name") == candidate_name for machine in machines)
    if removed:
        _require_success(
            seams.run(["podman", "machine", "rm", "--force", candidate_name], timeout),
            "candidate machine removal failed",
        )
    for candidate in candidate_paths:
        if seams.exists(candidate):
            seams.remove(candidate)
            removed = True
    if install_state.load_active() != prior:
        raise PodmanProvisioningError("active deployment changed during candidate cleanup")
    install_state.append_journal("candidate-cleanup-complete", candidate_name)
    return removed


def restore_release_package(
    retained_package: Path,
    retained_receipt: PackageReceipt,
    paths: PodmanPaths,
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    *,
    ownership: str,
    machine_name: str,
    explicit_failure: bool,
    prior_executable_sha256: str,
    timeout: float = 300.0,
    health_timeout: float = 60.0,
) -> None:
    """Restore one retained release-owned package after an explicit upgrade failure."""
    if not explicit_failure:
        raise PodmanProvisioningError("runtime upgrade failure was not recorded")
    if ownership != OWNERSHIP_RELEASE_OWNED:
        raise PodmanProvisioningError("refusing to restore Podman over operator-owned state")
    try:
        validate_podman_machine_name(machine_name)
    except PodmanMachineError as exc:
        raise PodmanProvisioningError("prior machine name is invalid") from exc
    verified = verify_installer_package(
        retained_package, catalog, seams, timeout=min(timeout, 30.0)
    )
    if verified != retained_receipt:
        raise PodmanProvisioningError("retained Podman receipt does not match the retained package")
    command = [_SUDO, _INSTALLER, "-pkg", str(retained_package), "-target", "/"]
    _require_success(seams.run(command, timeout), "retained Podman package could not be restored")
    if seams.file_sha256(paths.executable) != prior_executable_sha256:
        raise PodmanProvisioningError("restored Podman executable identity changed")
    inspected = _decode_documents(
        _require_success(
            seams.run(
                ["podman", "machine", "inspect", machine_name, "--format", "json"],
                health_timeout,
            ),
            "prior machine inspection failed",
        ).stdout
    )
    if len(inspected) != 1 or str(inspected[0].get("State", "")).lower() != "running":
        raise PodmanProvisioningError("prior Podman machine is not healthy")
    _require_success(
        seams.run(["podman", "--connection", machine_name, "info"], health_timeout),
        "prior Podman machine health check failed",
    )
    install_state.append_journal("podman-package-restored", manifest.release_id)


def _verify_artifact(path: Path, digest: str, label: str, seams: PodmanSeams) -> None:
    """Verify one released artifact through measured bytes before use."""
    if not seams.exists(path):
        raise PodmanProvisioningError(f"{label} is absent")
    if seams.file_sha256(path) != digest:
        raise PodmanProvisioningError(f"{label} digest does not match the release")


def _release_asset_name(name: str, label: str) -> str:
    """Require one direct filename for a released asset."""
    if _TOKEN_RE.fullmatch(name) is None:
        raise PodmanProvisioningError(f"{label} asset name is not confined")
    return name


def _external_source_path(root: Path, name: str, label: str) -> Path:
    """Return one direct source file that cannot escape the external asset root."""
    candidate = root / _release_asset_name(name, label)
    if candidate.is_symlink():
        raise PodmanProvisioningError(f"{label} asset cannot be a symlink")
    resolved = candidate.resolve(strict=False)
    if resolved.parent != root:
        raise PodmanProvisioningError(f"{label} asset escapes the release directory")
    return candidate


def _staging_target_path(root: Path, target: Path, label: str) -> Path:
    """Require one staging target to remain below the clean install root."""
    if target.is_symlink() or not target.resolve(strict=False).is_relative_to(root):
        raise PodmanProvisioningError(f"{label} target escapes the install root")
    return target


def _read_external_bytes(path: Path, label: str, seams: PodmanSeams) -> bytes:
    """Read one external release document at the provisioning boundary."""
    try:
        return seams.read_bytes(path)
    except OSError as exc:
        raise PodmanProvisioningError(f"{label} is absent or unreadable") from exc


_SourceAsset = tuple[str, Path, str | None, str]
_StagedAsset = tuple[Path, Path, str | None, str]


def _confined_staging_assets(
    specifications: tuple[_SourceAsset, ...], source_root: Path, target_root: Path
) -> list[_StagedAsset]:
    """Resolve all source and target names before any staging mutation."""
    staged: list[_StagedAsset] = []
    targets: set[Path] = set()
    for source_name, target, expected, label in specifications:
        source = _external_source_path(source_root, source_name, label)
        confined_target = _staging_target_path(target_root, target, label)
        if confined_target in targets:
            raise PodmanProvisioningError("release asset names select one target more than once")
        targets.add(confined_target)
        staged.append((source, confined_target, expected, label))
    return staged


def _verify_external_release(
    source_root: Path,
    manifest_source: Path,
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    staged: list[_StagedAsset],
    seams: PodmanSeams,
) -> bytes:
    """Verify bound metadata and every digest before staging starts."""
    catalog_bytes = _read_external_bytes(
        source_root / RELEASE_CATALOG_FILENAME, "release catalog", seams
    )
    manifest_bytes = _read_external_bytes(manifest_source, "release manifest", seams)
    try:
        source_catalog = ReleaseCatalog.from_mapping(_parse_canonical(catalog_bytes))
        source_manifest = parse_release_manifest(manifest_bytes)
    except CodexAdapterDistributionError as exc:
        raise PodmanProvisioningError("external release metadata is invalid") from exc
    if source_catalog != catalog or source_manifest != manifest:
        raise PodmanProvisioningError("external release metadata does not match the selection")
    if hashlib.sha256(catalog_bytes).hexdigest() != manifest.catalog_sha256:
        raise PodmanProvisioningError("release catalog digest does not match the release")
    for source, _target, expected, label in staged:
        if expected is not None:
            _verify_artifact(source, expected, label, seams)
    return manifest_bytes


def _write_staged_assets(
    staged: list[_StagedAsset],
    target_root: Path,
    release_root: Path,
    manifest_bytes: bytes,
    seams: PodmanSeams,
) -> None:
    """Copy verified assets and measure each staged result."""
    for source, target, expected, label in staged:
        _staging_target_path(target_root, target, label)
        try:
            seams.copy_file(source, target)
        except OSError as exc:
            raise PodmanProvisioningError(f"{label} could not be staged") from exc
        if expected is not None:
            _verify_artifact(target, expected, label, seams)
    staged_manifest = _read_external_bytes(
        release_root / RELEASE_MANIFEST_FILENAME, "release manifest", seams
    )
    if staged_manifest != manifest_bytes:
        raise PodmanProvisioningError("staged release manifest differs from the source")


def stage_release_assets(
    release_assets: Path,
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_root: Path,
    seams: PodmanSeams,
    *,
    release_manifest: Path | None = None,
) -> None:
    """Verify a complete external bundle, then stage it below the install root."""
    validate_manifest_against_catalog(manifest, catalog)
    try:
        if release_assets.is_symlink() or not release_assets.is_dir():
            raise PodmanProvisioningError("release asset directory is not a real directory")
        if install_root.is_symlink():
            raise PodmanProvisioningError("install root cannot be a symlink")
        source_root = release_assets.resolve(strict=True)
        target_root = install_root.resolve(strict=False)
    except OSError as exc:
        raise PodmanProvisioningError("release asset directory is not readable") from exc
    if source_root == target_root or source_root.is_relative_to(target_root):
        raise PodmanProvisioningError("release assets must stay outside the install root")

    release_root = install_root / "releases" / manifest.release_id
    paths = podman_paths(install_root, catalog.machine_image.asset)
    manifest_source = release_manifest or source_root / RELEASE_MANIFEST_FILENAME
    if manifest_source.parent.resolve(strict=False) != source_root:
        raise PodmanProvisioningError("release manifest must be a sibling of the release catalog")
    specifications = (
        (
            catalog.podman.installer_asset,
            release_root / "packages" / catalog.podman.installer_asset,
            manifest.podman_installer_sha256,
            "Podman installer",
        ),
        (
            catalog.machine_image.asset,
            paths.machine_image,
            manifest.machine_image_sha256,
            "machine image",
        ),
        (
            manifest.adapter_wheel_asset,
            release_root / manifest.adapter_wheel_asset,
            manifest.adapter_wheel_sha256,
            "adapter wheel",
        ),
        (
            manifest.oci_archive_asset,
            release_root / manifest.oci_archive_asset,
            manifest.oci_archive_sha256,
            "OCI archive",
        ),
        (
            manifest.sbom_asset,
            release_root / manifest.sbom_asset,
            manifest.sbom_sha256,
            "SBOM",
        ),
        (
            manifest.provenance_asset,
            release_root / manifest.provenance_asset,
            manifest.provenance_sha256,
            "provenance",
        ),
        (
            manifest.checksums_asset,
            release_root / manifest.checksums_asset,
            manifest.checksums_sha256,
            "checksums",
        ),
        (
            catalog.codex.artifact_asset,
            release_root / catalog.codex.artifact_asset,
            manifest.codex_artifact_sha256,
            "Codex artifact",
        ),
        (
            RELEASE_CATALOG_FILENAME,
            release_root / RELEASE_CATALOG_FILENAME,
            manifest.catalog_sha256,
            "release catalog",
        ),
        (manifest_source.name, release_root / RELEASE_MANIFEST_FILENAME, None, "release manifest"),
    )
    staged = _confined_staging_assets(specifications, source_root, target_root)
    manifest_bytes = _verify_external_release(
        source_root, manifest_source, catalog, manifest, staged, seams
    )
    seams.make_directory(install_root)
    seams.make_directory(release_root / "packages")
    seams.make_directory(install_root / "images")
    _write_staged_assets(staged, target_root, release_root, manifest_bytes, seams)


def _release_asset_requirements(
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_root: Path,
    paths: PodmanPaths,
) -> tuple[tuple[Path, str, str], ...]:
    """Return every payload whose digest is required before installation starts."""
    release_root = install_root / "releases" / manifest.release_id
    return (
        (paths.machine_image, manifest.machine_image_sha256, "machine image"),
        (
            release_root / "packages" / catalog.podman.installer_asset,
            manifest.podman_installer_sha256,
            "Podman installer",
        ),
        (
            release_root / manifest.adapter_wheel_asset,
            manifest.adapter_wheel_sha256,
            "adapter wheel",
        ),
        (release_root / manifest.oci_archive_asset, manifest.oci_archive_sha256, "OCI archive"),
        (release_root / manifest.sbom_asset, manifest.sbom_sha256, "SBOM"),
        (release_root / manifest.provenance_asset, manifest.provenance_sha256, "provenance"),
        (release_root / manifest.checksums_asset, manifest.checksums_sha256, "checksums"),
        (
            release_root / catalog.codex.artifact_asset,
            manifest.codex_artifact_sha256,
            "Codex artifact",
        ),
    )


def _verify_release_assets(
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_root: Path,
    paths: PodmanPaths,
    seams: PodmanSeams,
) -> None:
    """Bind the catalog and verify every payload before host or state mutation."""
    validate_manifest_against_catalog(manifest, catalog)
    for path, expected, label in _release_asset_requirements(
        catalog, manifest, install_root, paths
    ):
        _verify_artifact(path, expected, label, seams)


def _start_and_verify_machine(
    release_digest: str,
    paths: PodmanPaths,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    *,
    timeout: float,
) -> None:
    """Start the candidate and verify its running state and health."""
    name = f"hephaestus-isolation-{release_digest}"
    _require_success(
        seams.run(["podman", "machine", "start", name], timeout), "machine start failed"
    )
    install_state.append_journal("candidate-started", name)
    inspected = _decode_documents(
        _require_success(
            seams.run(["podman", "machine", "inspect", name, "--format", "json"], timeout),
            "running machine inspection failed",
        ).stdout
    )
    if len(inspected) != 1 or str(inspected[0].get("State", "")).lower() != "running":
        raise PodmanProvisioningError("candidate machine is not healthy")
    machine_image = inspected[0].get("Image")
    if not isinstance(machine_image, str) or Path(machine_image).name != paths.machine_image.name:
        raise PodmanProvisioningError("candidate machine image identity does not match the release")
    _require_success(
        seams.run(["podman", "--connection", name, "info"], timeout),
        "candidate machine health check failed",
    )


def install_adapter(
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_root: Path,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    operator_home: Path,
    *,
    image_loader: Callable[..., Any] | None = None,
    timeout: float = 300.0,
) -> InstallStateRecord:
    """Install and activate one verified release inside a recorded transaction."""
    digest = _mapping_digest(manifest)
    paths = podman_paths(install_root, catalog.machine_image.asset)
    release_root = install_root / "releases" / manifest.release_id
    package_path = release_root / "packages" / catalog.podman.installer_asset
    wheel_path = release_root / manifest.adapter_wheel_asset
    archive_path = release_root / manifest.oci_archive_asset
    name = f"hephaestus-isolation-{digest}"
    machine_created = False
    _verify_release_assets(catalog, manifest, install_root, paths, seams)
    install_state.initialize()
    try:
        observation = observe_podman_state(paths, install_state, seams, timeout=min(timeout, 30.0))
        ownership = classify_podman_ownership(observation, catalog, manifest)
        if ownership == OWNERSHIP_OPERATOR_INCOMPATIBLE:
            raise PodmanProvisioningError("incompatible operator-owned Podman installation")
        current = install_state.load_active()
        if current is not None and current.release_manifest_sha256 == digest:
            if current.machine_name != name or current.podman_ownership != ownership:
                raise PodmanProvisioningError("active state does not bind the selected release")
            lock = parse_deployment_lock_v2(
                seams.read_bytes(release_root / "deployment-lock-v2.json")
            )
            validate_lock_against_release(lock, manifest, catalog)
            return current
        install_state.append_journal("manifest-before-write", manifest.release_id)
        install_state.append_journal("candidate-package", name)
        install_state.append_journal("ownership-classified", ownership)
        if ownership == OWNERSHIP_ABSENT:
            install_state.append_journal("package-install-before", _PODMAN_PACKAGE_ID)
            install_locked_package(
                package_path,
                catalog,
                manifest,
                install_state,
                seams,
                paths.adapter_marker,
                timeout=timeout,
            )
        record = InstallStateRecord(
            schema_version=1,
            release_id=manifest.release_id,
            release_manifest_sha256=digest,
            machine_name=name,
            podman_ownership=ownership,
            release_directory=str(release_root),
        )
        install_state.append_journal("machine-init-before", name)
        create_candidate_machine(catalog, manifest, paths, seams, operator_home, timeout=timeout)
        machine_created = True
        install_state.append_journal("machine-created", name)
        install_state.append_journal("machine-start-before", name)
        _start_and_verify_machine(digest, paths, install_state, seams, timeout=timeout)
        install_state.append_journal("image-health", name)
        install_state.append_journal("image-load-before", manifest.oci_archive_sha256)
        if image_loader is None:
            _require_success(
                seams.run(
                    ["podman", "--connection", name, "image", "load", "--input", str(archive_path)],
                    timeout,
                ),
                "OCI archive load failed",
            )
        else:
            image_loader(archive_path, seams, timeout=timeout)
        inspected_image = _decode_documents(
            _require_success(
                seams.run(
                    [
                        "podman",
                        "--connection",
                        name,
                        "image",
                        "inspect",
                        manifest.oci_archive_sha256,
                        "--format",
                        "json",
                    ],
                    timeout,
                ),
                "loaded OCI image inspection failed",
            ).stdout
        )
        if len(inspected_image) != 1 or inspected_image[0].get("Id", "").removeprefix(
            "sha256:"
        ) != (manifest.oci_archive_sha256):
            raise PodmanProvisioningError("loaded OCI image identity does not match the release")
        install_state.append_journal("image-loaded", manifest.oci_archive_sha256)
        environment = release_root / "venv"
        install_state.append_journal("venv-before", name)
        _require_success(seams.run(["uv", "venv", str(environment)], timeout), "Python venv failed")
        install_state.append_journal("wheel-install-before", manifest.adapter_wheel_sha256)
        _require_success(
            seams.run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(environment / "bin" / "python"),
                    str(wheel_path),
                ],
                timeout,
            ),
            "adapter wheel installation failed",
        )
        install_state.append_journal("wheel-installed", manifest.adapter_wheel_sha256)
        seams.write_bytes(
            release_root / RELEASE_MANIFEST_FILENAME,
            canonical_json(manifest.to_mapping()),
        )
        seams.write_bytes(
            release_root / RELEASE_CATALOG_FILENAME,
            canonical_json(catalog.to_mapping()),
        )
        install_state.append_journal("release-metadata-written", manifest.release_id)
        lock_path = release_root / "deployment-lock-v2.json"
        install_state.append_journal("deployment-lock-before", manifest.release_id)
        lock = DeploymentLockV2.from_mapping(
            _deployment_mapping(
                manifest,
                catalog,
                record,
                install_root,
                paths,
                archive_path,
                wheel_path,
                inspected_image[0]["Id"].removeprefix("sha256:"),
                seams.file_sha256(paths.executable),
            )
        )
        validate_lock_against_release(lock, manifest, catalog)
        seams.write_bytes(lock_path, canonical_json(lock.to_mapping()))
        install_state.append_journal("deployment-lock-written", manifest.release_id)
        install_state.write_active(record)
    except Exception:
        if machine_created:
            remove_incomplete_candidate(
                name,
                (release_root,),
                install_root,
                manifest,
                install_state,
                seams,
                timeout=timeout,
            )
        install_state.append_journal("transaction-degraded", manifest.release_id)
        raise
    return record


def _deployment_mapping(
    manifest: ReleaseManifest,
    catalog: ReleaseCatalog,
    record: InstallStateRecord,
    install_root: Path,
    paths: PodmanPaths,
    archive_path: Path,
    wheel_path: Path,
    oci_loaded_digest: str,
    podman_executable_digest: str,
) -> dict[str, Any]:
    """Bind the deployed objects in a strict deployment-lock V2 mapping."""
    state = install_root / "state"
    return {
        "schema_version": 2,
        "release_manifest_sha256": record.release_manifest_sha256,
        "release_catalog_sha256": _mapping_digest(catalog),
        "release_id": manifest.release_id,
        "podman_version": catalog.podman.version,
        "podman_executable_path": str(paths.executable),
        "podman_executable_sha256": podman_executable_digest,
        "podman_package_receipt": _PODMAN_PACKAGE_ID,
        "podman_signing_identity": catalog.podman.signing_identity,
        "podman_ownership": record.podman_ownership,
        "install_state_path": str(state / "active.json"),
        "install_state_sha256": _mapping_digest(record),
        "install_root": record.release_directory,
        "machine_name": record.machine_name,
        "machine_provider": catalog.host.provider,
        "machine_rootful": not catalog.host.rootless,
        "machine_connection_changed": False,
        "machine_image_asset": catalog.machine_image.asset,
        "machine_image_sha256": catalog.machine_image.sha256,
        "machine_os_release": catalog.machine_image.version,
        "machine_os_repository": catalog.machine_image.release_repository,
        "oci_archive_path": str(archive_path),
        "oci_archive_sha256": manifest.oci_archive_sha256,
        "oci_loaded_digest": oci_loaded_digest,
        "oci_base_image_digest": manifest.oci_base_image_digest,
        "relay_policy_sha256": manifest.relay_policy_sha256,
        "codex_release_tag": catalog.codex.release_tag,
        "codex_artifact_sha256": manifest.codex_artifact_sha256,
        "adapter_wheel_path": str(wheel_path),
        "adapter_wheel_sha256": manifest.adapter_wheel_sha256,
        "host": catalog.host.to_mapping(),
        "resources": catalog.resources.to_mapping(),
        "protocol": catalog.protocol.to_mapping(),
    }


def upgrade_adapter(
    catalog: ReleaseCatalog,
    manifest: ReleaseManifest,
    install_root: Path,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    operator_home: Path,
    *,
    image_loader: Callable[..., Any] | None = None,
    timeout: float = 300.0,
) -> InstallStateRecord:
    """Install a candidate and restore a retained package after an explicit failure."""
    _verify_release_assets(
        catalog,
        manifest,
        install_root,
        podman_paths(install_root, catalog.machine_image.asset),
        seams,
    )
    journal_start = len(install_state.read_journal())
    prior = install_state.load_active() or install_state.load_prior_active()
    if prior is None:
        prior_executable_digest = catalog.podman.installer_sha256
    else:
        prior_executable_digest = seams.file_sha256(Path("/usr/local/bin/podman"))
    try:
        return install_adapter(
            catalog,
            manifest,
            install_root,
            install_state,
            seams,
            operator_home,
            image_loader=image_loader,
            timeout=timeout,
        )
    except Exception as error:
        if prior is None:
            raise
        journal = install_state.read_journal()[journal_start:]
        if not any(entry.phase == "package-install-before" for entry in journal):
            raise
        paths = podman_paths(install_root, catalog.machine_image.asset)
        package_path = Path(prior.release_directory) / "packages" / catalog.podman.installer_asset
        receipt = PackageReceipt(
            package_id=_PODMAN_PACKAGE_ID,
            version=catalog.podman.version,
            signing_identity=catalog.podman.signing_identity,
            installer_sha256=manifest.podman_installer_sha256,
        )
        try:
            restore_release_package(
                package_path,
                receipt,
                paths,
                catalog,
                manifest,
                install_state,
                seams,
                ownership=prior.podman_ownership,
                machine_name=prior.machine_name,
                explicit_failure=True,
                prior_executable_sha256=prior_executable_digest,
            )
            rollback_adapter(install_state)
        except Exception as recovery_error:
            raise PodmanProvisioningError(
                f"upgrade failed: {error}; retained-package restore failed: {recovery_error}"
            ) from error
        raise


def diagnose_install_state(install_state: InstallStateStore) -> InstallStateDiagnostic:
    """Return degraded-state diagnostics without mutating the store."""
    return install_state.diagnose()


def rollback_adapter(install_state: InstallStateStore) -> InstallStateRecord:
    """Reactivate the retained predecessor without touching operator state."""
    prior = install_state.load_prior_active()
    if prior is None:
        raise PodmanProvisioningError("no retained active deployment exists for rollback")
    install_state.append_journal("rollback", prior.release_id)
    install_state.write_active(prior)
    return prior


def remove_adapter(
    catalog: ReleaseCatalog | None,
    manifest: ReleaseManifest | None,
    install_root: Path,
    install_state: InstallStateStore,
    seams: PodmanSeams,
    *,
    timeout: float = 120.0,
) -> str:
    """Remove only the recorded release-owned deployment, never an arbitrary manifest target."""
    del catalog
    record = install_state.load_active() or install_state.load_prior_active()
    if record is None:
        return canonical_json({"removed": False, "operator_owned_preserved": True}).decode("utf-8")
    if record.podman_ownership != OWNERSHIP_RELEASE_OWNED:
        raise PodmanProvisioningError("refusing to remove operator-owned Podman state")
    if manifest is not None:
        if record.release_manifest_sha256 != _mapping_digest(manifest):
            raise PodmanProvisioningError("refusing to remove an unrecorded release")
        if record.release_id != manifest.release_id:
            raise PodmanProvisioningError("refusing to remove an unrecorded release")
    remove_incomplete_candidate(
        record.machine_name,
        (Path(record.release_directory),),
        install_root,
        manifest,
        install_state,
        seams,
        timeout=timeout,
    )
    install_state.append_journal("remove-active", record.release_id)
    active = install_state.active_path
    if active.exists():
        seams.remove(active)
    prior = install_state.prior_active_path
    if prior.exists():
        seams.remove(prior)
    install_state.append_journal("remove-complete", record.release_id)
    result = {"removed": True, "machine": record.machine_name, "operator_owned_preserved": True}
    return canonical_json(result).decode("utf-8")


def adapter_command_json(command: str, record: InstallStateRecord) -> str:
    """Render bounded canonical command output for an install-state record."""
    payload = dict(record.to_mapping())
    payload["command"] = command
    return canonical_json(payload).decode("utf-8")
