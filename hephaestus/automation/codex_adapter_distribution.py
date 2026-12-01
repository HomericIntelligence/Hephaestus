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
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, ClassVar, Self, cast

from hephaestus.automation.podman_machine_supervisor import (
    PodmanMachineError,
    validate_podman_machine_name,
)
from hephaestus.io.utils import write_secure
from hephaestus.utils.file_lock import LockUnavailableError, file_lock

CATALOG_FILENAME = "codex_adapter_release_catalog.json"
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
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z")
_TEST_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:-]{0,511}\Z")
_DETAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/=-]{0,511}\Z")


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
        f"hephaestus-codex-{lock.release_manifest_sha256}"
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
