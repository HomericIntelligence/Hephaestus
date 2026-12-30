"""Behavior tests for scripts/build_codex_adapter_release.py step 10 (#3062).

Every external boundary is a seam. The fake runner never starts uv, Podman, a
compiler, or a signer; it writes the command output into the in-memory file
system and records the exact argument vector.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    CodexAdapterDistributionError,
    canonical_json,
    load_release_catalog,
    parse_release_manifest,
    validate_manifest_against_catalog,
)

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "build_codex_adapter_release.py"
_WHEEL = b"wheel-bytes-produced-by-uv"
_OCI = b"oci-archive-bytes-produced-by-podman"
_PODMAN = b"locked-podman-installer"
_MACHINE = b"locked-machine-image"
_CODEX_NAME = "codex-aarch64-unknown-linux-musl"
ELF_AARCH64 = b"\x7fELF" + bytes([2, 1]) + b"\x00" * 12 + b"\xb7\x00" + b"\x00" * 46
_WHEEL_NAME = "hephaestus_agent_isolation_adapter-1.0.0-py3-none-any.whl"
_REVISION = "a" * 40
_RELEASE_ID = "codex-adapter-3062-test"
_FIXED_TIME = "2026-12-10T12:00:00Z"
_SIGNER = {
    "signer_identity": "TestSigner",
    "bundle_sha256": "3" * 64,
    "trusted_root_sha256": "4" * 64,
    "rekor_log_index": 7,
}


class MemoryFs:
    """In-memory file system with call recording for the build seams."""

    def __init__(self, files: dict[Path, bytes] | None = None) -> None:
        """Hold one initial file map and empty call logs."""
        self.files = dict(files or {})
        self.writes: list[Path] = []
        self.reads: list[Path] = []
        self.roots: list[Path] = []

    def resolve(self, path: Path) -> Path:
        """Resolve one path lexically without touching the real file system."""
        return Path(os.path.normpath(str(path)))

    def make_root(self, path: Path) -> None:
        """Record one requested root creation."""
        self.roots.append(path)

    def read(self, path: Path) -> bytes:
        """Return one held file or fail like a missing file."""
        self.reads.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path: Path, data: bytes) -> None:
        """Store one written file."""
        self.writes.append(path)
        self.files[path] = bytes(data)

    def list_directory(self, path: Path) -> tuple[str, ...]:
        """List held file names directly below one path."""
        return tuple(sorted(child.name for child in self.files if child.parent == path))


class FakeRunner:
    """Return recorded command results and materialize command outputs."""

    def __init__(
        self,
        fs: MemoryFs,
        *,
        signer_response: dict[str, Any] | None = None,
        signer_returncode: int = 0,
    ) -> None:
        """Hold the file system and the optional signer response."""
        self.fs = fs
        self.signer_response = signer_response
        self.signer_returncode = signer_returncode
        self.calls: list[tuple[tuple[str, ...], Path, bytes | None]] = []
        self.signing_payloads: list[bytes] = []

    def __call__(self, argv: tuple[str, ...], cwd: Path, stdin: bytes | None = None) -> Any:
        """Record one call and return one synthetic completed process."""
        self.calls.append((argv, cwd, stdin))
        if argv[:2] == ("uv", "build"):
            self.fs.write(cwd / _WHEEL_NAME, _WHEEL)
        elif argv[:2] == ("podman", "save"):
            output = Path(argv[argv.index("--output") + 1])
            self.fs.write(output, _OCI)
        elif str(argv[0]).endswith("sign-release"):
            self.signing_payloads.append(stdin or b"")
            document = canonical_json(self.signer_response).decode()
            return type(
                "Completed",
                (),
                {"returncode": self.signer_returncode, "stdout": document, "stderr": ""},
            )()
        return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()


@pytest.fixture
def module() -> Any:
    """Load the release builder script without importing scripts as a package."""
    spec = importlib.util.spec_from_file_location("build_codex_adapter_release", _SCRIPT)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    assert loaded is not None
    sys.modules[spec.name] = loaded
    spec.loader.exec_module(loaded)
    return loaded


def _resolved_catalog(oci_sha256: str) -> dict[str, Any]:
    """Return one catalog with every tracked placeholder resolved."""
    raw = load_release_catalog().to_mapping()
    raw["codex"]["release_tag"] = "v0.172.0"
    raw["codex"]["artifact_asset"] = _CODEX_NAME
    raw["codex"]["artifact_sha256"] = hashlib.sha256(ELF_AARCH64).hexdigest()
    raw["podman"]["installer_sha256"] = hashlib.sha256(_PODMAN).hexdigest()
    raw["machine_image"]["sha256"] = hashlib.sha256(_MACHINE).hexdigest()
    raw["host"]["supported_builds"] = ["23.6.0"]
    raw["oci"]["archive_asset"] = "adapter-oci-archive.tar"
    raw["oci"]["archive_sha256"] = oci_sha256
    raw["oci"]["base_image_ref"] = "docker.io/library/alpine"
    raw["oci"]["base_image_digest"] = "2" * 64
    raw["podman"]["signing_identity"] = "DeveloperIDInstallerExample"
    raw["relay"]["allowed_endpoints"] = ["https://provider.example/v1"]
    return raw


def _fixture(tmp_path: Path, module: Any, **kwargs: Any) -> dict[str, Any]:
    """Build one hermetic builder call with resolved catalog and fake seams."""
    oci_sha256 = hashlib.sha256(_OCI).hexdigest()
    catalog = _resolved_catalog(oci_sha256)
    catalog_path = tmp_path / "catalog.json"
    containerfile = tmp_path / "Containerfile"
    repo_root = tmp_path
    output_root = tmp_path / "build" / "release-3062"
    podman_installer = tmp_path / "podman-installer-macos-arm64.pkg"
    machine_image = tmp_path / "podman-machine.aarch64.applehv.raw.zst"
    codex_binary = tmp_path / _CODEX_NAME
    files = {
        catalog_path: canonical_json(catalog),
        containerfile: b"FROM scratch\n",
        podman_installer: _PODMAN,
        machine_image: _MACHINE,
        codex_binary: ELF_AARCH64,
    }
    fs = MemoryFs(files)
    runner = FakeRunner(fs, **kwargs)
    seams = module.BuildSeams(
        resolve=fs.resolve,
        make_root=fs.make_root,
        read=fs.read,
        write=fs.write,
        list_directory=fs.list_directory,
        run=runner,
        now=lambda: _FIXED_TIME,
    )
    return {
        "fs": fs,
        "runner": runner,
        "seams": seams,
        "repo_root": repo_root,
        "output_root": output_root,
        "catalog_path": catalog_path,
        "containerfile": containerfile,
        "catalog": catalog,
        "oci_sha256": oci_sha256,
        "podman_installer": podman_installer,
        "machine_image": machine_image,
        "codex_binary": codex_binary,
    }


def _build(module: Any, fixture: dict[str, Any], **overrides: Any) -> Any:
    """Invoke build_release with the fixture defaults and optional overrides."""
    arguments: dict[str, Any] = {
        "repo_root": fixture["repo_root"],
        "output_root": fixture["output_root"],
        "release_id": _RELEASE_ID,
        "source_revision": _REVISION,
        "catalog_path": fixture["catalog_path"],
        "containerfile": fixture["containerfile"],
        "podman_installer": fixture["podman_installer"],
        "machine_image": fixture["machine_image"],
        "codex_binary": fixture["codex_binary"],
        "codex_release_tag": "v0.172.0",
        "seams": fixture["seams"],
    }
    arguments.update(overrides)
    return module.build_release(**arguments)


def _complete_local_inputs(fixture: dict[str, Any]) -> dict[str, Path]:
    """Supply local bytes for every payload that a complete release must contain."""
    podman = fixture["repo_root"] / "podman-installer-macos-arm64.pkg"
    machine = fixture["repo_root"] / "podman-machine.aarch64.applehv.raw.zst"
    codex = fixture["repo_root"] / "codex-aarch64-unknown-linux-musl"
    fixture["fs"].files[podman] = b"locked-podman-installer"
    fixture["fs"].files[machine] = b"locked-machine-image"
    fixture["fs"].files[codex] = ELF_AARCH64
    catalog = _resolved_catalog(fixture["oci_sha256"])
    catalog["podman"]["installer_sha256"] = hashlib.sha256(b"locked-podman-installer").hexdigest()
    catalog["machine_image"]["sha256"] = hashlib.sha256(b"locked-machine-image").hexdigest()
    catalog["codex"]["artifact_asset"] = codex.name
    catalog["codex"]["artifact_sha256"] = hashlib.sha256(ELF_AARCH64).hexdigest()
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(catalog)
    fixture["catalog"] = catalog
    return {"podman_installer": podman, "machine_image": machine, "codex_binary": codex}


def test_parser_accepts_explicit_locked_asset_inputs(tmp_path: Path, module: Any) -> None:
    """The command surface accepts each local payload needed for a complete bundle."""
    arguments = module._build_parser().parse_args(
        [
            "--output-root",
            str(tmp_path / "build" / "release"),
            "--release-id",
            _RELEASE_ID,
            "--source-revision",
            _REVISION,
            "--codex-binary",
            str(tmp_path / _CODEX_NAME),
            "--podman-installer",
            str(tmp_path / "podman.pkg"),
            "--machine-image",
            str(tmp_path / "machine.raw.zst"),
        ]
    )

    assert arguments.codex_binary == tmp_path / _CODEX_NAME
    assert arguments.podman_installer == tmp_path / "podman.pkg"
    assert arguments.machine_image == tmp_path / "machine.raw.zst"


def test_complete_bundle_emits_bound_catalog_and_every_payload(tmp_path: Path, module: Any) -> None:
    """A complete release publishes each input and its non-recursive integrity records."""
    fixture = _fixture(tmp_path, module)
    inputs = _complete_local_inputs(fixture)
    source_catalog = fixture["fs"].files[fixture["catalog_path"]]

    result = _build(module, fixture, **inputs)

    root = fixture["output_root"]
    catalog = fixture["catalog"]
    expected_payloads = {
        _WHEEL_NAME: _WHEEL,
        "adapter-oci-archive.tar": _OCI,
        inputs["codex_binary"].name: ELF_AARCH64,
        catalog["podman"]["installer_asset"]: b"locked-podman-installer",
        catalog["machine_image"]["asset"]: b"locked-machine-image",
    }
    for name, payload in expected_payloads.items():
        assert fixture["fs"].files[root / name] == payload
    bound_catalog_bytes = fixture["fs"].files[root / "release-catalog.json"]
    assert bound_catalog_bytes == canonical_json(catalog)
    assert b"PLACEHOLDER" not in bound_catalog_bytes
    assert fixture["fs"].files[fixture["catalog_path"]] == source_catalog

    provenance = json.loads(fixture["fs"].files[root / "adapter-provenance.json"])
    provenance_names = {record["name"] for record in provenance["artifacts"]}
    assert provenance_names == {
        *expected_payloads,
        "release-catalog.json",
        "adapter-sbom.json",
    }
    checksum_lines = fixture["fs"].files[root / "checksums.txt"].decode().splitlines()
    checksum_names = {line.split("  ")[2] for line in checksum_lines}
    assert checksum_names == provenance_names | {"adapter-provenance.json"}
    for line in checksum_lines:
        digest, size, name = line.split("  ")
        payload = fixture["fs"].files[root / name]
        assert digest == hashlib.sha256(payload).hexdigest()
        assert int(size) == len(payload)
    assert {record.name for record in result.artifacts} == checksum_names | {
        "checksums.txt",
        "release-manifest.json",
    }


@pytest.mark.parametrize("input_name", ["podman_installer", "machine_image", "codex_binary"])
def test_wrong_local_asset_digest_stops_before_build_commands(
    tmp_path: Path, module: Any, input_name: str
) -> None:
    """A local payload that differs from its bound digest cannot start a build."""
    fixture = _fixture(tmp_path, module)
    inputs = _complete_local_inputs(fixture)
    path = inputs[input_name]
    payload = bytearray(fixture["fs"].files[path])
    payload[-1] ^= 1
    fixture["fs"].files[path] = bytes(payload)

    with pytest.raises(module.BuildReleaseError, match="digest"):
        _build(module, fixture, **inputs)

    assert fixture["runner"].calls == []
    assert fixture["fs"].writes == []


@pytest.mark.parametrize("input_name", ["podman_installer", "machine_image", "codex_binary"])
def test_missing_local_asset_stops_before_build_commands(
    tmp_path: Path, module: Any, input_name: str
) -> None:
    """A missing local payload cannot start a build or publish a partial bundle."""
    fixture = _fixture(tmp_path, module)
    inputs = _complete_local_inputs(fixture)
    del fixture["fs"].files[inputs[input_name]]

    with pytest.raises(module.BuildReleaseError, match="not readable"):
        _build(module, fixture, **inputs)

    assert fixture["runner"].calls == []
    assert fixture["fs"].writes == []


def test_output_root_outside_build_is_rejected(tmp_path: Path, module: Any) -> None:
    """Verify that an output root outside the repository build root is rejected."""
    fixture = _fixture(tmp_path, module)
    with pytest.raises(module.BuildReleaseError, match="build root"):
        _build(module, fixture, output_root=tmp_path / "elsewhere")
    assert fixture["fs"].writes == []
    assert fixture["runner"].calls == []


def test_output_root_parent_traversal_is_rejected(tmp_path: Path, module: Any) -> None:
    """Verify that parent traversal cannot escape the repository build root."""
    fixture = _fixture(tmp_path, module)
    with pytest.raises(module.BuildReleaseError, match="build root"):
        _build(module, fixture, output_root=tmp_path / "build" / ".." / "escape")
    assert fixture["fs"].writes == []


def test_output_root_symlink_component_is_rejected(tmp_path: Path, module: Any) -> None:
    """Verify that a symlinked output path is rejected by the default resolver."""
    real_root = tmp_path / "real"
    real_root.mkdir()
    link = tmp_path / "build-link"
    link.symlink_to(real_root, target_is_directory=True)
    seams = replace(_fixture(tmp_path, module)["seams"], resolve=module.default_seams().resolve)
    with pytest.raises(module.BuildReleaseError, match="symlink"):
        module.resolve_output_root(tmp_path, link, seams)


def test_unresolved_placeholder_catalog_is_rejected(tmp_path: Path, module: Any) -> None:
    """Verify that an unresolved PLACEHOLDER catalog cannot fabricate a release."""
    fixture = _fixture(tmp_path, module)
    catalog = _resolved_catalog(fixture["oci_sha256"])
    catalog["codex"]["artifact_asset"] = "PLACEHOLDER-codex-artifact"
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(catalog)
    with pytest.raises(module.BuildReleaseError, match="PLACEHOLDER"):
        _build(module, fixture, codex_binary=None)
    assert fixture["runner"].calls == []
    assert fixture["fs"].writes == []


def test_all_zero_digest_is_rejected(tmp_path: Path, module: Any) -> None:
    """Verify that an all-zero digest is rejected as an unresolved identity."""
    fixture = _fixture(tmp_path, module)
    catalog = _resolved_catalog(fixture["oci_sha256"])
    catalog["codex"]["artifact_sha256"] = "0" * 64
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(catalog)
    with pytest.raises(module.BuildReleaseError, match="unresolved"):
        _build(module, fixture, codex_binary=None)


def test_build_produces_artifacts_with_real_digests_and_sizes(tmp_path: Path, module: Any) -> None:
    """Verify that each artifact digest and size comes from the produced bytes."""
    fixture = _fixture(tmp_path, module)
    result = _build(module, fixture)
    by_name = {record.name: record for record in result.artifacts}
    assert by_name[_WHEEL_NAME].sha256 == hashlib.sha256(_WHEEL).hexdigest()
    assert by_name[_WHEEL_NAME].size == len(_WHEEL)
    assert by_name["adapter-oci-archive.tar"].sha256 == hashlib.sha256(_OCI).hexdigest()
    assert by_name["adapter-oci-archive.tar"].size == len(_OCI)
    assert fixture["fs"].files[fixture["output_root"] / _WHEEL_NAME] == _WHEEL
    assert fixture["fs"].files[fixture["output_root"] / "adapter-oci-archive.tar"] == _OCI
    assert result.manifest.adapter_wheel_sha256 == hashlib.sha256(_WHEEL).hexdigest()
    assert result.manifest.oci_archive_sha256 == hashlib.sha256(_OCI).hexdigest()


def test_checksums_asset_is_correct_and_sorted(tmp_path: Path, module: Any) -> None:
    """Verify that the checksums asset lists exact digests and sizes in name order."""
    fixture = _fixture(tmp_path, module)
    _build(module, fixture)
    text = fixture["fs"].files[fixture["output_root"] / "checksums.txt"].decode()
    lines = text.splitlines()
    assert lines == sorted(lines, key=lambda line: line.split("  ")[2])
    for line in lines:
        digest, size, name = line.split("  ")
        payload = fixture["fs"].files[fixture["output_root"] / name]
        assert digest == hashlib.sha256(payload).hexdigest()
        assert int(size) == len(payload)
    assert {line.split("  ")[2] for line in lines} == {
        _WHEEL_NAME,
        "adapter-oci-archive.tar",
        "adapter-sbom.json",
        "adapter-provenance.json",
        "release-catalog.json",
        _CODEX_NAME,
        fixture["catalog"]["podman"]["installer_asset"],
        fixture["catalog"]["machine_image"]["asset"],
    }


def test_manifest_is_strict_canonical_and_round_trips(tmp_path: Path, module: Any) -> None:
    """Verify that the built manifest parses from its canonical bytes and binds the catalog."""
    fixture = _fixture(tmp_path, module)
    result = _build(module, fixture)
    encoded = fixture["fs"].files[fixture["output_root"] / "release-manifest.json"]
    assert encoded == canonical_json(result.manifest.to_mapping())
    assert parse_release_manifest(encoded) == result.manifest
    catalog = module.ReleaseCatalog.from_mapping(fixture["catalog"])
    validate_manifest_against_catalog(result.manifest, catalog)
    assert result.manifest.source_revision == _REVISION
    assert result.manifest.release_id == _RELEASE_ID
    assert (
        result.manifest.catalog_sha256
        == hashlib.sha256(canonical_json(fixture["catalog"])).hexdigest()
    )


def test_unsigned_build_has_no_signature_and_never_calls_signer(
    tmp_path: Path, module: Any
) -> None:
    """Verify that an unsigned build marks the status and never invokes a signer."""
    fixture = _fixture(tmp_path, module)
    result = _build(module, fixture)
    assert result.signature_status == "unsigned"
    assert result.manifest.signature.signer_identity == "unsigned"
    assert not any(argv[0].endswith("sign") for argv, _, _ in fixture["runner"].calls)
    provenance = json.loads(fixture["fs"].files[fixture["output_root"] / "adapter-provenance.json"])
    assert provenance["signature_status"] == "unsigned"


def test_signed_build_uses_explicit_signer_output(tmp_path: Path, module: Any) -> None:
    """Verify that an explicit signer supplies the only real signature block."""
    fixture = _fixture(tmp_path, module, signer_response=_SIGNER)
    signer_command = str(tmp_path / "bin" / "sign-release")
    result = _build(module, fixture, signer=signer_command)
    assert result.signature_status == "signed"
    assert result.manifest.signature.signer_identity == "TestSigner"
    assert result.manifest.signature.bundle_sha256 == "3" * 64
    assert result.manifest.signature.trusted_root_sha256 == "4" * 64
    assert result.manifest.signature.rekor_log_index == 7
    payload = fixture["runner"].signing_payloads[0].strip().decode()
    assert len(payload) == 64
    assert all(character in "0123456789abcdef" for character in payload)


def test_signer_must_be_an_absolute_explicit_command(tmp_path: Path, module: Any) -> None:
    """Verify that relative or empty signer commands are refused."""
    fixture = _fixture(tmp_path, module)
    with pytest.raises(module.BuildReleaseError, match="signer"):
        _build(module, fixture, signer="relative-sign")
    with pytest.raises(module.BuildReleaseError, match="signer"):
        _build(module, fixture, signer="   ")


def test_failed_signer_is_fail_closed(tmp_path: Path, module: Any) -> None:
    """Verify that a failed signer prevents publication of a manifest."""
    fixture = _fixture(tmp_path, module, signer_response=_SIGNER, signer_returncode=2)
    with pytest.raises(module.BuildReleaseError, match="signer"):
        _build(module, fixture, signer=str(tmp_path / "bin" / "sign-release"))
    assert (fixture["output_root"] / "release-manifest.json") not in fixture["fs"].files


def test_signer_response_with_fake_digest_is_rejected(tmp_path: Path, module: Any) -> None:
    """Verify that a signer cannot supply an all-zero signature digest."""
    fake = dict(_SIGNER, bundle_sha256="0" * 64)
    fixture = _fixture(tmp_path, module, signer_response=fake)
    with pytest.raises(module.BuildReleaseError, match="signer"):
        _build(module, fixture, signer=str(tmp_path / "bin" / "sign-release"))


def test_commands_are_fixed_vectors_through_the_seam(tmp_path: Path, module: Any) -> None:
    """Verify that only the fixed uv and Podman vectors run inside the output root."""
    fixture = _fixture(tmp_path, module)
    _build(module, fixture)
    observed = [argv for argv, _, _ in fixture["runner"].calls]
    assert observed[0][:2] == ("uv", "build")
    assert observed[1][:2] == ("podman", "build")
    assert observed[2][:2] == ("podman", "save")
    for _, cwd, _ in fixture["runner"].calls:
        assert cwd == fixture["output_root"]


def test_build_output_is_deterministic(tmp_path: Path, module: Any) -> None:
    """Verify that identical inputs and a fixed clock produce identical bytes."""
    names = (
        "adapter-sbom.json",
        "adapter-provenance.json",
        "checksums.txt",
        "release-manifest.json",
        "release-catalog.json",
        _CODEX_NAME,
        "podman-installer-macos-arm64.pkg",
        "podman-machine.aarch64.applehv.raw.zst",
    )
    snapshots: list[dict[str, bytes]] = []
    for _index in range(2):
        fixture = _fixture(tmp_path, module)
        _build(module, fixture)
        snapshots.append(
            {name: fixture["fs"].files[fixture["output_root"] / name] for name in names}
        )
    assert snapshots[0] == snapshots[1]


def test_missing_containerfile_is_rejected_before_publication(tmp_path: Path, module: Any) -> None:
    """Verify that a missing tracked Containerfile stops the release build."""
    fixture = _fixture(tmp_path, module)
    del fixture["fs"].files[fixture["containerfile"]]
    with pytest.raises(module.BuildReleaseError, match="Containerfile"):
        _build(module, fixture)
    assert fixture["runner"].calls == []


def _resolved_inputs(fixture: dict[str, Any]) -> dict[str, Any]:
    """Return explicit measured inputs for the tracked placeholder catalog."""
    codex = fixture["repo_root"] / "codex-aarch64-unknown-linux-musl"
    fixture["fs"].files[codex] = ELF_AARCH64
    return {
        "supported_build": "25A999",
        "codex_binary": codex,
        "codex_release_tag": "rust-v0.172.0",
        "relay_endpoint": "https://api.openai.com/v1",
        "base_image_digest": "6" * 64,
        "podman_signing_identity": "DeveloperIDInstaller-Observed-Publisher",
    }


def test_explicit_identity_bindings_resolve_the_locked_catalog(tmp_path: Path, module: Any) -> None:
    """Explicit host evidence binds every released identity without a placeholder."""
    fixture = _fixture(tmp_path, module)
    raw = load_release_catalog().to_mapping()
    raw["podman"]["installer_sha256"] = hashlib.sha256(_PODMAN).hexdigest()
    raw["machine_image"]["sha256"] = hashlib.sha256(_MACHINE).hexdigest()
    inputs = _resolved_inputs(fixture)
    containerfile = fixture["containerfile"]
    fixture["fs"].files[containerfile] = (
        "FROM docker.io/library/python:3.13-slim@sha256:" + "6" * 64 + "\n"
    ).encode()
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(raw)
    result = _build(module, fixture, **inputs)
    catalog = result.manifest
    assert catalog.codex_artifact_sha256 == hashlib.sha256(ELF_AARCH64).hexdigest()
    assert catalog.catalog_sha256 != hashlib.sha256(canonical_json(raw)).hexdigest()
    assert result.manifest.oci_archive_sha256 == catalog.oci_archive_sha256
    assert not any("PLACEHOLDER" in str(value) for value in result.manifest.to_mapping().values())
    bound_catalog = fixture["fs"].files[fixture["output_root"] / "release-catalog.json"]
    assert b"PLACEHOLDER" not in bound_catalog
    assert bound_catalog != canonical_json(raw)
    assert hashlib.sha256(bound_catalog).hexdigest() == catalog.catalog_sha256
    assert fixture["fs"].files[fixture["catalog_path"]] == canonical_json(raw)


def test_unresolved_input_still_fails_closed(tmp_path: Path, module: Any) -> None:
    """A missing measured Codex identity still blocks the release."""
    fixture = _fixture(tmp_path, module)
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(
        load_release_catalog().to_mapping()
    )
    with pytest.raises(module.BuildReleaseError, match="PLACEHOLDER"):
        _build(module, fixture, codex_release_tag="rust-v0.172.0")
    assert fixture["runner"].calls == []


def test_unsupported_relay_endpoint_is_rejected(tmp_path: Path, module: Any) -> None:
    """Relay endpoints must be explicit HTTPS destinations, never a guessed provider."""
    fixture = _fixture(tmp_path, module)
    with pytest.raises(module.BuildReleaseError, match="HTTPS"):
        _build(module, fixture, relay_endpoint="http://provider.example/v1")


def test_base_image_digest_must_match_containerfile(tmp_path: Path, module: Any) -> None:
    """A caller cannot claim a digest that disagrees with the pinned base image."""
    fixture = _fixture(tmp_path, module)
    base_image_digest = "6" * 64
    fixture["fs"].files[fixture["containerfile"]] = (
        "FROM python:3.13-slim@sha256:" + "7" * 64 + "\n"
    ).encode()
    with pytest.raises(module.BuildReleaseError, match="does not match"):
        _build(module, fixture, base_image_digest=base_image_digest)


def test_non_linux_codex_binary_is_rejected(tmp_path: Path, module: Any) -> None:
    """A host ELF identity is required before binding a Codex binary."""
    fixture = _fixture(tmp_path, module)
    fixture["fs"].files[tmp_path / "codex.fake"] = b"not-an-elf"
    with pytest.raises(module.BuildReleaseError, match="Linux ELF"):
        _build(
            module,
            fixture,
            codex_binary=tmp_path / "codex.fake",
            codex_release_tag="rust-v0.172.0",
        )


def test_unparseable_containerfile_cannot_prove_base_image_identity(
    tmp_path: Path, module: Any
) -> None:
    """A supplied base digest still must be provably present in Containerfile."""
    fixture = _fixture(tmp_path, module)
    fixture["fs"].files[fixture["containerfile"]] = b"FROM scratch AS runtime\n"
    with pytest.raises(module.BuildReleaseError, match="does not match"):
        _build(module, fixture, base_image_digest="6" * 64)


def test_measured_archive_digest_replaces_a_preexisting_catalog_digest(
    tmp_path: Path, module: Any
) -> None:
    """A stale catalog digest cannot outrank the digest of saved OCI bytes."""
    fixture = _fixture(tmp_path, module)
    catalog = dict(fixture["catalog"])
    catalog["oci"]["archive_sha256"] = "0" * 64
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(catalog)
    result = _build(module, fixture)
    measured = hashlib.sha256(_OCI).hexdigest()
    assert result.manifest.oci_archive_sha256 == measured
    assert result.manifest.oci_archive_sha256 != "0" * 64


@pytest.mark.parametrize(
    ("field", "value", "expected_error"),
    [
        ("podman_signing_identity", "Developer ID Installer: Observed Publisher", "identity"),
        ("supported_build", " ", "supported build"),
        ("base_image_digest", "not-a-digest", "invalid"),
    ],
)
def test_invalid_explicit_identity_inputs_are_rejected(
    tmp_path: Path, module: Any, field: str, value: str, expected_error: str
) -> None:
    """Explicit identity input is bounded and fail-closed when invalid."""
    fixture = _fixture(tmp_path, module)
    with pytest.raises(module.BuildReleaseError, match=expected_error):
        _build(module, fixture, **{field: value})


def test_codex_binary_requires_an_explicit_release_tag(tmp_path: Path, module: Any) -> None:
    """A measured binary never fabricates its release identity."""
    fixture = _fixture(tmp_path, module)
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(
        load_release_catalog().to_mapping()
    )
    fixture["fs"].files[tmp_path / "codex"] = ELF_AARCH64
    with pytest.raises(module.BuildReleaseError, match="release tag"):
        _build(module, fixture, codex_binary=tmp_path / "codex", codex_release_tag=None)


@pytest.mark.parametrize(
    "binary",
    [
        ELF_AARCH64[:4] + b"\x01" + ELF_AARCH64[5:],
        ELF_AARCH64[:5] + b"\x02" + ELF_AARCH64[6:],
        ELF_AARCH64[:18] + b"\x3e\x00" + ELF_AARCH64[20:],
    ],
)
def test_non_aarch64_linux_elf_is_rejected(tmp_path: Path, module: Any, binary: bytes) -> None:
    """The Codex binary must remain 64-bit little-endian Linux aarch64."""
    fixture = _fixture(tmp_path, module)
    fixture["fs"].files[tmp_path / "codex"] = binary
    with pytest.raises(module.BuildReleaseError, match="aarch64"):
        _build(module, fixture, codex_binary=tmp_path / "codex")


def test_catalog_shape_is_validated_before_bound_fields(tmp_path: Path, module: Any) -> None:
    """Malformed source schema fails at the boundary instead of a field access error."""
    fixture = _fixture(tmp_path, module)
    raw = load_release_catalog().to_mapping()
    del raw["oci"]
    fixture["fs"].files[fixture["catalog_path"]] = canonical_json(raw)
    with pytest.raises(CodexAdapterDistributionError):
        _build(module, fixture)
    assert fixture["runner"].calls == []


def test_release_catalog_placeholder_values_stay_unresolved_at_base() -> None:
    """Verify that the tracked catalog still carries unresolved placeholders."""
    raw = load_release_catalog().to_mapping()
    with pytest.raises(CodexAdapterDistributionError):
        parse_release_manifest(canonical_json({"not": "a manifest"}))
    assert "PLACEHOLDER" in raw["podman"]["signing_identity"]
