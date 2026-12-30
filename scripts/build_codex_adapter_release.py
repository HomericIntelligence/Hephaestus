#!/usr/bin/env python3
"""Build one complete Codex Podman adapter release under the repository build root.

The builder produces the adapter wheel, the OCI archive, the locked Codex,
Podman, and machine payloads, a bound catalog, checksums, an SBOM, unsigned
provenance, and a strict release manifest. Every external call uses an injected
seam so tests never start uv, Podman, a compiler, or a signer.

Usage:
    python3 scripts/build_codex_adapter_release.py \
        --output-root build/codex-adapter-release \
        --release-id codex-adapter-3062 \
        --source-revision <40-hex-commit> \
        --codex-binary /absolute/path/to/codex \
        --podman-installer /absolute/path/to/podman.pkg \
        --machine-image /absolute/path/to/machine.raw.zst \
        [--signer /absolute/path/to/signer]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hephaestus.automation.codex_adapter_distribution import (
    RELEASE_CATALOG_FILENAME,
    CodexAdapterDistributionError,
    ManifestSignature,
    ReleaseCatalog,
    ReleaseManifest,
    canonical_json,
    parse_release_manifest,
    validate_manifest_against_catalog,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BUILD_ROOT_NAME = "build"
DEFAULT_CATALOG = (
    REPOSITORY_ROOT / "hephaestus" / "automation" / "codex_adapter_release_catalog.json"
)
DEFAULT_ADAPTER_PACKAGE = REPOSITORY_ROOT / "packages" / "hephaestus_agent_isolation_adapter"
DEFAULT_CONTAINERFILE = DEFAULT_ADAPTER_PACKAGE / "Containerfile"
SBOM_ASSET = "adapter-sbom.json"
PROVENANCE_ASSET = "adapter-provenance.json"
CHECKSUMS_ASSET = "checksums.txt"
MANIFEST_ASSET = "release-manifest.json"
CATALOG_ASSET = RELEASE_CATALOG_FILENAME
UNSIGNED = "unsigned"
SIGNED = "signed"
UNSIGNED_SIGNER = UNSIGNED
BUILDER_IDENTITY = "scripts/build_codex_adapter_release.py"
_COMMAND_TIMEOUT_S = 1800
_MAX_DOCUMENT_BYTES = 1024 * 1024

_ZERO_DIGEST_RE = re.compile(r"0{40}|0{64}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()/-]{0,511}\Z")
_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[^\s]*)?\Z")
_SIGNING_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()/-]{0,255}\Z")
_REVISION_RE = re.compile(r"[0-9a-f]{40}\Z")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


class BuildReleaseError(RuntimeError):
    """Report one fail-closed release-build refusal."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Hold the bounded result of one injected external command."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """Bind one produced artifact to its exact bytes."""

    name: str
    sha256: str
    size: int

    def to_mapping(self) -> dict[str, Any]:
        """Return the JSON-ready representation of this record."""
        return {"name": self.name, "sha256": self.sha256, "size": self.size}


@dataclass(frozen=True, slots=True)
class BuildSeams:
    """Hold every injected filesystem, command, and clock boundary."""

    resolve: Callable[[Path], Path]
    make_root: Callable[[Path], None]
    read: Callable[[Path], bytes]
    write: Callable[[Path, bytes], None]
    list_directory: Callable[[Path], tuple[str, ...]]
    run: Callable[[tuple[str, ...], Path, bytes | None], CommandResult]
    now: Callable[[], str]


@dataclass(frozen=True, slots=True)
class ReleaseBuildResult:
    """Return the strict manifest, its artifact identities, and the sign-off status."""

    output_root: Path
    manifest: ReleaseManifest
    artifacts: tuple[ArtifactRecord, ...]
    signature_status: str


def default_resolve(path: Path) -> Path:
    """Resolve one path after rejecting symlinked path components."""
    candidate = path.expanduser()
    absolute = candidate if candidate.is_absolute() else Path.cwd() / candidate
    for component in (absolute, *absolute.parents):
        if component.is_symlink():
            raise BuildReleaseError("output path cannot contain a symlink")
    return absolute.resolve()


def default_make_root(path: Path) -> None:
    """Create one owner-only output root."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def default_read(path: Path) -> bytes:
    """Read one input document."""
    return path.read_bytes()


def default_write(path: Path, data: bytes) -> None:
    """Write one generated artifact below the output root."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(data)


def default_list_directory(path: Path) -> tuple[str, ...]:
    """List the names directly below one output directory."""
    return tuple(sorted(child.name for child in path.iterdir()))


def default_now() -> str:
    """Return the current UTC wall clock as a bounded ISO-8601 token."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_run(argv: tuple[str, ...], cwd: Path, stdin: bytes | None = None) -> CommandResult:
    """Run one bounded external command without a shell."""
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd),
            input=stdin,
            capture_output=True,
            check=False,
            timeout=_COMMAND_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildReleaseError("build command could not run") from exc
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout.decode("utf-8", errors="replace"),
        stderr=completed.stderr.decode("utf-8", errors="replace"),
    )


def default_seams() -> BuildSeams:
    """Return the live filesystem, command, and clock seams."""
    return BuildSeams(
        resolve=default_resolve,
        make_root=default_make_root,
        read=default_read,
        write=default_write,
        list_directory=default_list_directory,
        run=default_run,
        now=default_now,
    )


def resolve_output_root(repo_root: Path, output_root: Path, seams: BuildSeams) -> Path:
    """Return an output root only when it stays inside the repository build root."""
    build_root = seams.resolve(repo_root / BUILD_ROOT_NAME)
    resolved = seams.resolve(output_root)
    if resolved != build_root and build_root not in resolved.parents:
        raise BuildReleaseError("output root is outside the repository build root")
    return resolved


def _read_input(seams: BuildSeams, path: Path, label: str) -> bytes:
    """Read one required input through the filesystem seam."""
    try:
        data = seams.read(path)
    except OSError as exc:
        raise BuildReleaseError(f"{label} is not readable") from exc
    if not data:
        raise BuildReleaseError(f"{label} is empty")
    return data


def _read_locked_input(
    seams: BuildSeams, path: Path | None, expected_sha256: str, label: str
) -> bytes:
    """Read one required payload and bind its bytes to the locked catalog digest."""
    if path is None:
        raise BuildReleaseError(f"{label} input is required")
    data = _read_input(seams, path, label)
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise BuildReleaseError(f"{label} digest does not match the locked catalog")
    return data


def _canonical_document(data: bytes | str, label: str) -> dict[str, Any]:
    """Parse one bounded canonical JSON object."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if not raw or len(raw) > _MAX_DOCUMENT_BYTES:
        raise BuildReleaseError(f"{label} exceeds the size limit")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuildReleaseError(f"{label} is not valid JSON") from exc
    if not isinstance(document, dict) or canonical_json(document) != raw:
        raise BuildReleaseError(f"{label} is not canonical JSON")
    return document


def _reject_unresolved(value: object, label: str, path: str = "$") -> None:
    """Reject placeholders and zero digests anywhere in a locked document."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_unresolved(item, label, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_unresolved(item, label, f"{path}[{index}]")
    elif isinstance(value, str):
        if "PLACEHOLDER" in value.upper():
            raise BuildReleaseError(f"{label} has an unresolved PLACEHOLDER at {path}")
        if _ZERO_DIGEST_RE.fullmatch(value):
            raise BuildReleaseError(f"{label} has an unresolved digest at {path}")


def _bind_catalog_inputs(
    document: dict[str, Any],
    release_id: str,
    *,
    supported_build: str | None,
    codex_binary: Path | None,
    codex_binary_bytes: bytes | None,
    codex_release_tag: str | None,
    relay_endpoint: str | None,
    base_image_digest: str | None,
    containerfile_bytes: bytes,
) -> dict[str, Any]:
    """Bind explicitly measured catalog inputs instead of leaving placeholders."""
    document = dict(document)
    if document["oci"]["archive_asset"].startswith("PLACEHOLDER"):
        document["oci"]["archive_asset"] = f"codex-adapter-oci-{release_id}.tar.zst"
    if supported_build is not None:
        if _TEXT_RE.fullmatch(supported_build) is None:
            raise BuildReleaseError("supported build is invalid")
        document["host"]["supported_builds"] = [supported_build]
    if relay_endpoint is not None:
        if _URL_RE.fullmatch(relay_endpoint) is None:
            raise BuildReleaseError("relay endpoint must be an HTTPS URL")
        document["relay"]["allowed_endpoints"] = [relay_endpoint]
    if codex_release_tag is not None:
        if _TEXT_RE.fullmatch(codex_release_tag) is None:
            raise BuildReleaseError("Codex release tag is invalid")
        document["codex"]["release_tag"] = codex_release_tag
    if codex_binary is not None:
        if document["codex"]["release_tag"].startswith("PLACEHOLDER"):
            raise BuildReleaseError("Codex release tag is required with a Codex binary")
        if codex_binary_bytes is None:
            raise BuildReleaseError("Codex binary input is required")
        binary = codex_binary_bytes
        if len(binary) < 64 or binary[:4] != b"\x7fELF":
            raise BuildReleaseError("Codex binary is not a Linux ELF executable")
        if binary[4] != 2 or binary[5] != 1 or int.from_bytes(binary[18:20], "little") != 183:
            raise BuildReleaseError("Codex binary is not aarch64 Linux")
        asset = document["codex"]["artifact_asset"]
        if not asset.startswith("PLACEHOLDER") and asset != codex_binary.name:
            raise BuildReleaseError("Codex artifact name does not match the locked catalog")
        measured = hashlib.sha256(binary).hexdigest()
        locked = document["codex"]["artifact_sha256"]
        if not _ZERO_DIGEST_RE.fullmatch(locked) and locked != measured:
            raise BuildReleaseError("Codex binary digest does not match the locked catalog")
        document["codex"]["artifact_asset"] = codex_binary.name
        document["codex"]["artifact_sha256"] = measured
    image = re.search(
        r"^FROM\s+(?:--platform=\S+\s+)?(?P<image>[^\s@]+)@sha256:(?P<digest>[0-9a-f]{64})$",
        containerfile_bytes.decode("utf-8"),
        re.MULTILINE,
    )
    if base_image_digest is not None:
        if _SHA256_RE.fullmatch(base_image_digest) is None:
            raise BuildReleaseError("base image digest is invalid")
        if image is None or image.group("digest") != base_image_digest:
            raise BuildReleaseError("base image digest does not match the Containerfile")
        document["oci"]["base_image_digest"] = base_image_digest
    elif image is not None:
        document["oci"]["base_image_digest"] = image.group("digest")
    if image is not None and document["oci"]["base_image_ref"].startswith("PLACEHOLDER"):
        document["oci"]["base_image_ref"] = image.group("image")
    return document


def _record(name: str, data: bytes) -> ArtifactRecord:
    """Bind one artifact name to the digest and size of its exact bytes."""
    return ArtifactRecord(
        name=name,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
    )


def _unsigned_signature() -> ManifestSignature:
    """Return the explicit unsigned marker, never a claim of a signature."""
    return ManifestSignature(
        signer_identity=UNSIGNED_SIGNER,
        bundle_sha256=hashlib.sha256(b"unsigned-bundle").hexdigest(),
        trusted_root_sha256=hashlib.sha256(b"unsigned-trusted-root").hexdigest(),
        rekor_log_index=0,
    )


def _parse_signer(command: str) -> tuple[str, ...]:
    """Parse one explicit absolute signer command without a shell."""
    try:
        argv = tuple(shlex.split(command))
    except ValueError as exc:
        raise BuildReleaseError("signer command is invalid") from exc
    if not argv or not Path(argv[0]).is_absolute():
        raise BuildReleaseError("signer command must be an absolute executable")
    return argv


def _run_command(
    seams: BuildSeams,
    argv: Sequence[str],
    cwd: Path,
    label: str,
    *,
    stdin: bytes | None = None,
) -> CommandResult:
    """Run one command through the seam and refuse a nonzero result."""
    result = seams.run(tuple(argv), cwd, stdin)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-500:]
        raise BuildReleaseError(f"{label} command failed: {detail}")
    return result


def build_release(
    *,
    repo_root: Path,
    output_root: Path,
    release_id: str,
    source_revision: str,
    signer: str | None = None,
    catalog_path: Path | None = None,
    containerfile: Path | None = None,
    adapter_package: Path | None = None,
    supported_build: str | None = None,
    codex_binary: Path | None = None,
    podman_installer: Path | None = None,
    machine_image: Path | None = None,
    codex_release_tag: str | None = None,
    relay_endpoint: str | None = None,
    base_image_digest: str | None = None,
    podman_signing_identity: str | None = None,
    seams: BuildSeams | None = None,
) -> ReleaseBuildResult:
    """Build one bound release entirely through the injected seams."""
    boundary = seams if seams is not None else default_seams()
    if _TOKEN_RE.fullmatch(release_id) is None:
        raise BuildReleaseError("release id is invalid")
    if _REVISION_RE.fullmatch(source_revision) is None:
        raise BuildReleaseError("source revision is invalid")

    root = resolve_output_root(repo_root, output_root, boundary)
    boundary.make_root(root)

    catalog_source = catalog_path if catalog_path is not None else DEFAULT_CATALOG
    catalog_bytes = _read_input(boundary, catalog_source, "release catalog")
    catalog_document = _canonical_document(catalog_bytes, "release catalog")
    # Validate the complete input structure before reading any binding fields.
    ReleaseCatalog.from_mapping(catalog_document)
    containerfile_source = containerfile if containerfile is not None else DEFAULT_CONTAINERFILE
    containerfile_bytes = _read_input(boundary, containerfile_source, "Containerfile")
    codex_binary_bytes = (
        _read_input(boundary, codex_binary, "Codex binary") if codex_binary is not None else None
    )
    catalog_document = _bind_catalog_inputs(
        catalog_document,
        release_id,
        supported_build=supported_build,
        codex_binary=codex_binary,
        codex_binary_bytes=codex_binary_bytes,
        codex_release_tag=codex_release_tag,
        relay_endpoint=relay_endpoint,
        base_image_digest=base_image_digest,
        containerfile_bytes=containerfile_bytes,
    )
    if podman_signing_identity is not None:
        if _SIGNING_IDENTITY_RE.fullmatch(podman_signing_identity) is None:
            raise BuildReleaseError("Podman signing identity is invalid")
        catalog_document["podman"]["signing_identity"] = podman_signing_identity
    # The OCI digest is measured after the build saves the archive. All other
    # unresolved identities are still rejected before the first build command.
    pending_validation = dict(catalog_document)
    pending_validation["oci"] = dict(catalog_document["oci"])
    del pending_validation["oci"]["archive_sha256"]
    _reject_unresolved(pending_validation, "release catalog")
    catalog = ReleaseCatalog.from_mapping(catalog_document)
    if codex_binary_bytes is None:
        raise BuildReleaseError("Codex binary input is required")
    podman_installer_bytes = _read_locked_input(
        boundary,
        podman_installer,
        catalog.podman.installer_sha256,
        "Podman installer",
    )
    machine_image_bytes = _read_locked_input(
        boundary,
        machine_image,
        catalog.machine_image.sha256,
        "machine image",
    )

    package_source = adapter_package if adapter_package is not None else DEFAULT_ADAPTER_PACKAGE
    wheel_argv = (
        "uv",
        "build",
        str(package_source),
        "--out-dir",
        str(root),
    )
    _run_command(boundary, wheel_argv, root, "wheel build")
    wheel_names = [name for name in boundary.list_directory(root) if name.endswith(".whl")]
    if len(wheel_names) != 1:
        raise BuildReleaseError("wheel build did not produce exactly one wheel")
    wheel_name = wheel_names[0]
    wheel_bytes = _read_input(boundary, root / wheel_name, "adapter wheel")

    image_tag = f"hephaestus-isolation-adapter:{source_revision[:12]}"
    image_build_argv = (
        "podman",
        "build",
        "--file",
        str(containerfile_source),
        "--tag",
        image_tag,
        str(containerfile_source.parent),
    )
    _run_command(boundary, image_build_argv, root, "OCI image build")
    archive_asset = catalog.oci.archive_asset
    archive_name = (
        f"codex-adapter-oci-{release_id}.tar.zst"
        if archive_asset.startswith("PLACEHOLDER")
        else archive_asset
    )
    archive_path = root / archive_name
    image_save_argv = (
        "podman",
        "save",
        "--format",
        "oci-archive",
        "--output",
        str(archive_path),
        image_tag,
    )
    _run_command(boundary, image_save_argv, root, "OCI archive export")
    archive_bytes = _read_input(boundary, archive_path, "OCI archive")
    archive_record = _record(archive_name, archive_bytes)

    catalog_document["oci"]["archive_asset"] = archive_name
    catalog_document["oci"]["archive_sha256"] = archive_record.sha256
    _reject_unresolved(catalog_document, "release catalog")
    catalog = ReleaseCatalog.from_mapping(catalog_document)
    catalog_bytes = canonical_json(catalog_document)
    catalog_digest = hashlib.sha256(catalog_bytes).hexdigest()
    wheel_record = _record(wheel_name, wheel_bytes)
    codex_record = _record(catalog.codex.artifact_asset, codex_binary_bytes)
    podman_record = _record(catalog.podman.installer_asset, podman_installer_bytes)
    machine_record = _record(catalog.machine_image.asset, machine_image_bytes)
    catalog_record = _record(CATALOG_ASSET, catalog_bytes)
    sbom_document: dict[str, Any] = {
        "schema_version": 1,
        "release_id": release_id,
        "source_revision": source_revision,
        "generator": BUILDER_IDENTITY,
        "catalog_sha256": catalog_digest,
        "components": [
            wheel_record.to_mapping(),
            archive_record.to_mapping(),
            codex_record.to_mapping(),
            podman_record.to_mapping(),
            machine_record.to_mapping(),
        ],
    }
    sbom_bytes = canonical_json(sbom_document)
    sbom_record = _record(SBOM_ASSET, sbom_bytes)

    signature_status = SIGNED if signer is not None else UNSIGNED
    generated_at = boundary.now()
    if _TIME_RE.fullmatch(generated_at) is None:
        raise BuildReleaseError("build clock returned an invalid timestamp")
    provenance_document: dict[str, Any] = {
        "schema_version": 1,
        "release_id": release_id,
        "source_revision": source_revision,
        "generated_at": generated_at,
        "builder": BUILDER_IDENTITY,
        "signature_status": signature_status,
        "catalog_sha256": catalog_digest,
        "containerfile_sha256": hashlib.sha256(containerfile_bytes).hexdigest(),
        "commands": [list(wheel_argv), list(image_build_argv), list(image_save_argv)],
        "artifacts": [
            wheel_record.to_mapping(),
            archive_record.to_mapping(),
            codex_record.to_mapping(),
            podman_record.to_mapping(),
            machine_record.to_mapping(),
            catalog_record.to_mapping(),
            sbom_record.to_mapping(),
        ],
    }
    provenance_bytes = canonical_json(provenance_document)
    provenance_record = _record(PROVENANCE_ASSET, provenance_bytes)

    checksum_lines = [
        f"{record.sha256}  {record.size}  {record.name}"
        for record in sorted(
            (
                wheel_record,
                archive_record,
                codex_record,
                podman_record,
                machine_record,
                catalog_record,
                sbom_record,
                provenance_record,
            ),
            key=lambda record: record.name,
        )
    ]
    checksums_bytes = ("\n".join(checksum_lines) + "\n").encode("utf-8")
    checksums_record = _record(CHECKSUMS_ASSET, checksums_bytes)

    manifest_document: dict[str, Any] = {
        "schema_version": 1,
        "release_id": release_id,
        "source_revision": source_revision,
        "catalog_sha256": catalog_digest,
        "adapter_wheel_asset": wheel_name,
        "adapter_wheel_sha256": wheel_record.sha256,
        "oci_archive_asset": archive_name,
        "oci_archive_sha256": archive_record.sha256,
        "sbom_asset": SBOM_ASSET,
        "sbom_sha256": sbom_record.sha256,
        "provenance_asset": PROVENANCE_ASSET,
        "provenance_sha256": provenance_record.sha256,
        "checksums_asset": CHECKSUMS_ASSET,
        "checksums_sha256": checksums_record.sha256,
        "podman_installer_sha256": catalog.podman.installer_sha256,
        "machine_image_sha256": catalog.machine_image.sha256,
        "oci_base_image_digest": catalog.oci.base_image_digest,
        "codex_artifact_sha256": catalog.codex.artifact_sha256,
        "relay_policy_sha256": hashlib.sha256(
            canonical_json(catalog.relay.to_mapping())
        ).hexdigest(),
        "host": catalog.host.to_mapping(),
        "resources": catalog.resources.to_mapping(),
        "signature": _unsigned_signature().to_mapping(),
    }
    payload = canonical_json(
        {key: value for key, value in manifest_document.items() if key != "signature"}
    )
    payload_digest = hashlib.sha256(payload).hexdigest()
    if signer is not None:
        signer_argv = _parse_signer(signer)
        result = _run_command(
            boundary,
            signer_argv,
            root,
            "signer",
            stdin=(payload_digest + "\n").encode("utf-8"),
        )
        response = _canonical_document(result.stdout, "signer response")
        signature = ManifestSignature.from_mapping(response)
        if signature.signer_identity == UNSIGNED_SIGNER or any(
            _ZERO_DIGEST_RE.fullmatch(digest)
            for digest in (signature.bundle_sha256, signature.trusted_root_sha256)
        ):
            raise BuildReleaseError("signer response contains an unresolved signature")
        manifest_document["signature"] = signature.to_mapping()

    manifest = ReleaseManifest.from_mapping(manifest_document)
    validate_manifest_against_catalog(manifest, catalog)
    manifest_bytes = canonical_json(manifest.to_mapping())
    if parse_release_manifest(manifest_bytes) != manifest:
        raise BuildReleaseError("release manifest did not round-trip canonically")
    if _SHA256_RE.fullmatch(hashlib.sha256(manifest_bytes).hexdigest()) is None:
        raise BuildReleaseError("release manifest digest is invalid")
    manifest_record = _record(MANIFEST_ASSET, manifest_bytes)

    for name, data in (
        (catalog.codex.artifact_asset, codex_binary_bytes),
        (catalog.podman.installer_asset, podman_installer_bytes),
        (catalog.machine_image.asset, machine_image_bytes),
        (CATALOG_ASSET, catalog_bytes),
        (SBOM_ASSET, sbom_bytes),
        (PROVENANCE_ASSET, provenance_bytes),
        (CHECKSUMS_ASSET, checksums_bytes),
        (MANIFEST_ASSET, manifest_bytes),
    ):
        boundary.write(root / name, data)

    return ReleaseBuildResult(
        output_root=root,
        manifest=manifest,
        artifacts=(
            wheel_record,
            archive_record,
            codex_record,
            podman_record,
            machine_record,
            catalog_record,
            sbom_record,
            provenance_record,
            checksums_record,
            manifest_record,
        ),
        signature_status=signature_status,
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the release-builder command parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPOSITORY_ROOT)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--signer", default=None)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--containerfile", type=Path, default=DEFAULT_CONTAINERFILE)
    parser.add_argument("--adapter-package", type=Path, default=DEFAULT_ADAPTER_PACKAGE)
    parser.add_argument("--supported-build")
    parser.add_argument("--codex-binary", type=Path)
    parser.add_argument("--podman-installer", type=Path, required=True)
    parser.add_argument("--machine-image", type=Path, required=True)
    parser.add_argument("--codex-release-tag")
    parser.add_argument("--relay-endpoint")
    parser.add_argument("--base-image-digest")
    parser.add_argument("--podman-signing-identity")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the release builder and print its bounded JSON summary."""
    args = _build_parser().parse_args(argv)
    try:
        result = build_release(
            repo_root=args.repo_root,
            output_root=args.output_root,
            release_id=args.release_id,
            source_revision=args.source_revision,
            signer=args.signer,
            catalog_path=args.catalog,
            containerfile=args.containerfile,
            adapter_package=args.adapter_package,
            supported_build=args.supported_build,
            codex_binary=args.codex_binary,
            podman_installer=args.podman_installer,
            machine_image=args.machine_image,
            codex_release_tag=args.codex_release_tag,
            relay_endpoint=args.relay_endpoint,
            base_image_digest=args.base_image_digest,
            podman_signing_identity=args.podman_signing_identity,
        )
    except (BuildReleaseError, CodexAdapterDistributionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    summary = {
        "output_root": str(result.output_root),
        "release_id": result.manifest.release_id,
        "source_revision": result.manifest.source_revision,
        "signature_status": result.signature_status,
        "manifest_sha256": next(
            record.sha256 for record in result.artifacts if record.name == MANIFEST_ASSET
        ),
        "artifacts": [record.to_mapping() for record in result.artifacts],
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
