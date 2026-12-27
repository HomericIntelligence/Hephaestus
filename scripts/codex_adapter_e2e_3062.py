#!/usr/bin/env python3
"""Collect issue 3062 end-to-end evidence from a released, clean host.

The runner executes one ordered workflow: clean-host preflight, released install,
plan, implementation, review, accepted-remediation resume, publication receipt,
and cleanup. It records the command output, identities, and publication receipts
that the injected command runner actually observes. It never invents an identity
or a receipt. External commands, host probing, and evidence output are seams so
hermetic tests exercise the whole sequence without a real host.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from hephaestus.errors import boundary_main
from hephaestus.io.utils import write_secure

ISSUE_NUMBER = 3062
DEFAULT_EVIDENCE_ROOT = Path("build/evidence/codex-adapter-3062")
DEFAULT_TIMEOUT_SECONDS = 900.0
STEP_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
DIGEST_RE = re.compile(r"(sha256:)?([0-9a-f]{64})\b")
SESSION_RE = re.compile(r"session[=: ]([0-9a-fA-F-]{36})\b")
PUBLICATION_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


def _queue_step(executable: str, *stage_args: str) -> tuple[str, ...]:
    """Return one local queue invocation bound to the installed adapter."""
    return (
        executable,
        "--issues",
        "{fixture_issue}",
        *stage_args,
        "--max-workers",
        "1",
        "--agent",
        "codex",
        "--codex-isolation-adapter",
        "podman-applehv",
        "--codex-isolation-deployment-lock",
        "{deployment_lock}",
        "--codex-isolation-deployment-lock-sha256",
        "{deployment_lock_sha256}",
        "--no-learn",
        "--json",
    )


STEP_TEMPLATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "install",
        (
            "hephaestus-install-agent-isolation-adapter",
            "install",
            "--release-manifest",
            "{manifest}",
            "--release-assets",
            "{release_assets}",
            "--install-root",
            "{install_root}",
        ),
    ),
    ("plan", _queue_step("hephaestus-plan-issues")),
    (
        "implementation",
        _queue_step("hephaestus-automation-loop", "--stages", "implementation"),
    ),
    ("review", _queue_step("hephaestus-review-prs")),
    (
        "accepted-remediation-resume",
        _queue_step("hephaestus-automation-loop", "--stages", "implementation"),
    ),
    (
        "publication-receipts",
        (
            "gh",
            "pr",
            "view",
            "{publication_url}",
            "--json",
            "url,number,state,headRefOid",
        ),
    ),
    (
        "cleanup",
        (
            "hephaestus-install-agent-isolation-adapter",
            "remove",
            "--install-root",
            "{install_root}",
        ),
    ),
)

RECEIPT_STEP_NAMES = frozenset(
    {"plan", "implementation", "review", "accepted-remediation-resume", "publication-receipts"}
)
SESSION_RECEIPT_STEP_NAMES = frozenset({"implementation", "accepted-remediation-resume"})
REQUIRED_STEP_NAMES = frozenset({"install", "cleanup", *RECEIPT_STEP_NAMES})
QUEUE_EXECUTABLES = frozenset(
    {
        "hephaestus-automation-loop",
        "hephaestus-plan-issues",
        "hephaestus-implement-issues",
        "hephaestus-review-prs",
    }
)


class EvidenceError(RuntimeError):
    """Report a broken evidence boundary without producing a fabricated record."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Observed result of one external command."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    """Run one external command through an injectable boundary."""

    def __call__(self, argv: tuple[str, ...], *, cwd: Path, timeout: float) -> CommandResult:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class HostProbe:
    """Observed clean-host facts collected before any workflow command."""

    machine: str
    system: str
    supported_build: bool
    podman_executable: str | None
    podman_receipts: tuple[str, ...] = ()
    machine_config_paths: tuple[str, ...] = ()
    adapter_paths: tuple[str, ...] = ()
    observations: tuple[tuple[str, str], ...] = ()

    @property
    def unclean_findings(self) -> tuple[str, ...]:
        """Return stable names for every observed violation of a clean host."""
        findings: list[str] = []
        if self.system != "darwin":
            findings.append("operating-system-darwin")
        if self.machine != "arm64":
            findings.append("architecture-arm64")
        if not self.supported_build:
            findings.append("supported-macos-build")
        if self.podman_executable:
            findings.append("podman-executable")
        if self.podman_receipts:
            findings.append("podman-package-receipt")
        if self.machine_config_paths:
            findings.append("podman-machine-state")
        if self.adapter_paths:
            findings.append("adapter-install-state")
        return tuple(findings)


class HostProber(Protocol):
    """Observe host cleanliness through an injectable boundary."""

    def __call__(self, *, install_root: Path, manifest: Path) -> HostProbe:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class StepTemplate:
    """One named workflow command template."""

    name: str
    argv: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StepRecord:
    """One executed workflow command and the identities observed in it."""

    name: str
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    artifact_identities: tuple[str, ...] = ()
    session_identity: str | None = None
    publication_receipt: str | None = None

    def to_mapping(self) -> dict[str, Any]:
        """Return the evidence mapping written for this step."""
        return {
            "name": self.name,
            "argv": list(self.argv),
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "artifact_identities": list(self.artifact_identities),
            "session_identity": self.session_identity,
            "publication_receipt": self.publication_receipt,
        }


def _required_receipt_missing(
    step: StepRecord,
    prior_steps: Sequence[StepRecord],
    observed_output: str,
) -> bool:
    """Return whether a successful command lacks its required observed receipt."""
    if step.name not in RECEIPT_STEP_NAMES:
        return False
    if not observed_output.strip():
        return True
    if step.name == "publication-receipts" and step.publication_receipt is None:
        return True
    if step.name in SESSION_RECEIPT_STEP_NAMES and step.session_identity is None:
        return True
    if step.name == "accepted-remediation-resume":
        implementation = next(item for item in prior_steps if item.name == "implementation")
        return step.session_identity != implementation.session_identity
    return False


@dataclass(frozen=True, slots=True)
class WorkflowReport:
    """Result of one evidence run."""

    outcome: str
    steps: tuple[StepRecord, ...] = ()
    failure: dict[str, Any] | None = None
    preflight: dict[str, Any] = field(default_factory=dict)


def render_step_argv(template: Sequence[str], values: Mapping[str, str]) -> tuple[str, ...]:
    """Substitute declared placeholders and refuse unresolved ones."""

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        value = values.get(key)
        if value is None:
            raise EvidenceError(f"unresolved step placeholder: {key}")
        return value

    rendered: list[str] = []
    for part in template:
        value = PLACEHOLDER_RE.sub(replace, part)
        if "{" in value or "}" in value:
            raise EvidenceError(f"malformed step argument: {part}")
        rendered.append(value)
    return tuple(rendered)


def extract_artifact_identities(stdout: str) -> tuple[str, ...]:
    """Return distinct artifact digests that appear in observed output."""
    identities: list[str] = []
    for match in DIGEST_RE.finditer(stdout):
        identity = f"sha256:{match.group(2)}" if match.group(1) else match.group(2)
        if identity not in identities:
            identities.append(identity)
    return tuple(identities)


def extract_session_id(stdout: str) -> str | None:
    """Return the session identity that a command reported, if any."""
    match = SESSION_RE.search(stdout)
    return match.group(1) if match else None


def extract_publication_receipt(stdout: str) -> str | None:
    """Return the host publication receipt that a command reported, if any."""
    match = PUBLICATION_RE.search(stdout)
    return match.group(0) if match else None


def validate_evidence_root(evidence_root: Path, repo_root: Path) -> Path:
    """Keep all evidence inside the repository build directory."""
    build_root = (repo_root / "build").resolve()
    resolved = evidence_root.resolve()
    if resolved != build_root and build_root not in resolved.parents:
        raise EvidenceError("evidence root must be inside the repository build directory")
    return resolved


def _installed_deployment_lock(install_root: Path) -> tuple[str, str]:
    """Return the active deployment-lock path and its measured SHA-256."""
    active_path = install_root / "state" / "active.json"
    try:
        active = json.loads(active_path.read_text(encoding="utf-8"))
        release_root = Path(active["release_directory"])
        lock_path = release_root / "deployment-lock-v2.json"
        if not release_root.is_absolute() or lock_path.is_symlink() or not lock_path.is_file():
            raise EvidenceError("active deployment lock is unavailable")
        lock_bytes = lock_path.read_bytes()
    except (KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        raise EvidenceError("active deployment lock is unavailable") from exc
    return str(lock_path), hashlib.sha256(lock_bytes).hexdigest()


def load_step_templates(step_file: Path | None) -> tuple[StepTemplate, ...]:
    """Load an operator-supplied step list or the documented workflow."""
    if step_file is None:
        return tuple(StepTemplate(name, argv) for name, argv in STEP_TEMPLATES)
    payload = json.loads(step_file.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise EvidenceError("step file must contain a list of steps")
    templates: list[StepTemplate] = []
    names: set[str] = set()
    for entry in payload:
        if not isinstance(entry, dict):
            raise EvidenceError("each step must be an object")
        name = entry.get("name")
        argv = entry.get("argv")
        if not isinstance(name, str) or STEP_NAME_RE.fullmatch(name) is None:
            raise EvidenceError("each step needs a safe name")
        if name in names:
            raise EvidenceError(f"duplicate step name: {name}")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            raise EvidenceError(f"step {name} needs a nonempty argv of strings")
        names.add(name)
        templates.append(StepTemplate(name, tuple(argv)))
    if not REQUIRED_STEP_NAMES.issubset(names):
        raise EvidenceError("step file must include all required evidence steps")
    return tuple(templates)


def _run_command(argv: tuple[str, ...], *, cwd: Path, timeout: float) -> CommandResult:
    """Run one fixed-argument command without a shell."""
    completed = subprocess.run(
        list(argv),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        shell=False,
    )
    return CommandResult(argv, completed.returncode, completed.stdout, completed.stderr)


def _host_command(argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    """Run one bounded host fact query without a shell or a missing-host crash."""
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
            shell=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", "host command unavailable")


def _observed_host_facts(
    *, install_root: Path, manifest: Path
) -> tuple[HostProbe, tuple[tuple[str, str], ...]]:
    """Collect host facts from fixed commands and filesystem checks."""
    observations: list[tuple[str, str]] = []
    sw_vers = _host_command(("/usr/bin/sw_vers", "-buildVersion"))
    build_version = sw_vers.stdout.strip()
    observations.append(("sw_vers_build_version", sw_vers.stdout))

    pkgutil = _host_command(("/usr/sbin/pkgutil", "--pkgs"))
    observations.append(("pkgutil_pkgs", pkgutil.stdout))
    receipts = tuple(line for line in pkgutil.stdout.splitlines() if "podman" in line.lower())

    config_root = Path.home() / ".config" / "containers"
    data_root = Path.home() / ".local" / "share" / "containers"
    machine_paths = tuple(
        str(path)
        for path in (
            config_root,
            config_root / "podman",
            config_root / "podman" / "machine",
            config_root / "containers.conf",
            data_root,
            data_root / "podman",
        )
        if path.exists() or path.is_symlink()
    )
    adapter_candidates = (
        install_root,
        Path.home() / ".codex",
        Path.home() / ".config" / "codex",
        Path(tempfile.gettempdir()) / "hephaestus-codex",
    )
    adapter_paths = tuple(
        str(path) for path in adapter_candidates if path.exists() or path.is_symlink()
    )

    try:
        release = json.loads(manifest.read_text(encoding="utf-8"))
        supported = tuple(release.get("host", {}).get("supported_builds", ()))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"release manifest is unreadable: {manifest}") from exc
    if not supported or any("PLACEHOLDER" in value for value in supported):
        raise EvidenceError("release manifest has no resolved supported macOS build")

    probe = HostProbe(
        machine=platform.machine().lower(),
        system=sys.platform,
        supported_build=build_version in supported,
        podman_executable=shutil.which("podman"),
        podman_receipts=receipts,
        machine_config_paths=machine_paths,
        adapter_paths=adapter_paths,
        observations=tuple(observations),
    )
    return probe, tuple(observations)


def observe_host(*, install_root: Path, manifest: Path) -> HostProbe:
    """Return observed clean-host facts for the default boundary."""
    probe, _ = _observed_host_facts(install_root=install_root, manifest=manifest)
    return probe


def _write_evidence(
    *,
    evidence_root: Path,
    report: WorkflowReport,
    probe: HostProbe | None,
) -> None:
    """Write only the facts that the run actually observed."""
    evidence_root.mkdir(parents=True, exist_ok=True)
    evidence_root.chmod(0o700)
    preflight: dict[str, Any] = {}
    if probe is not None:
        preflight = {
            "machine": probe.machine,
            "system": probe.system,
            "supported_build": probe.supported_build,
            "podman_executable": probe.podman_executable,
            "podman_receipts": list(probe.podman_receipts),
            "machine_config_paths": list(probe.machine_config_paths),
            "adapter_paths": list(probe.adapter_paths),
            "unclean_findings": list(probe.unclean_findings),
            "observations": [{"label": k, "output": v} for k, v in probe.observations],
        }
    payload = {
        "schema_version": 1,
        "issue_number": ISSUE_NUMBER,
        "outcome": report.outcome,
        "failure": report.failure,
        "preflight": preflight,
        "steps": [step.to_mapping() for step in report.steps],
    }
    write_secure(
        evidence_root / "run.json",
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
    )
    write_secure(
        evidence_root / "preflight.json",
        json.dumps(preflight, indent=2, sort_keys=True) + "\n",
    )
    steps_root = evidence_root / "steps"
    steps_root.mkdir(parents=True, exist_ok=True)
    for index, step in enumerate(report.steps, start=1):
        write_secure(
            steps_root / f"{index:02d}-{step.name}.json",
            json.dumps(step.to_mapping(), indent=2, sort_keys=True) + "\n",
        )


def run_workflow(
    *,
    manifest: Path,
    install_root: Path,
    fixture_repository: Path,
    fixture_issue: int,
    evidence_root: Path,
    repo_root: Path,
    command_runner: CommandRunner,
    host_probe: HostProber,
    require_clean_host: bool = True,
    steps_file: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> WorkflowReport:
    """Run the evidence workflow and record only observed results."""
    if not require_clean_host:
        raise EvidenceError("--require-clean-host is required for real-host evidence")
    resolved_evidence = validate_evidence_root(evidence_root, repo_root)
    if not manifest.is_file():
        raise EvidenceError(f"release manifest does not exist: {manifest}")
    if not fixture_repository.is_dir():
        raise EvidenceError(f"fixture repository does not exist: {fixture_repository}")
    if timeout <= 0:
        raise EvidenceError("command timeout must be positive")

    probe = host_probe(install_root=install_root, manifest=manifest)
    if probe.unclean_findings:
        findings = ", ".join(probe.unclean_findings)
        _write_evidence(
            evidence_root=resolved_evidence,
            report=WorkflowReport(outcome="blocked"),
            probe=probe,
        )
        raise EvidenceError(f"unclean host: {findings}")

    templates = load_step_templates(steps_file)
    values: dict[str, str] = {
        "manifest": str(manifest),
        "release_assets": str(manifest.parent),
        "install_root": str(install_root),
        "fixture_repository": str(fixture_repository),
        "fixture_issue": str(fixture_issue),
    }
    records: list[StepRecord] = []
    failure: dict[str, Any] | None = None
    for template in templates:
        if template.name == "publication-receipts" and "publication_url" not in values:
            failure = {"step": template.name, "error": "missing-required-receipt"}
            break
        try:
            argv = render_step_argv(template.argv, values)
        except EvidenceError as exc:
            failure = {"step": template.name, "error": str(exc)}
            break
        cwd = fixture_repository if argv[0] in QUEUE_EXECUTABLES else repo_root
        result = command_runner(argv, cwd=cwd, timeout=timeout)
        observed_output = f"{result.stdout}\n{result.stderr}"
        record = StepRecord(
            name=template.name,
            argv=argv,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            artifact_identities=extract_artifact_identities(observed_output),
            session_identity=extract_session_id(observed_output),
            publication_receipt=extract_publication_receipt(observed_output),
        )
        records.append(record)
        if record.publication_receipt:
            values["publication_url"] = record.publication_receipt
        if result.returncode != 0:
            failure = {"step": template.name, "returncode": result.returncode}
            break
        if template.name == "install":
            try:
                lock_path, lock_digest = _installed_deployment_lock(install_root)
            except EvidenceError as exc:
                failure = {"step": template.name, "error": str(exc)}
                break
            values["deployment_lock"] = lock_path
            values["deployment_lock_sha256"] = lock_digest
        if _required_receipt_missing(record, records, observed_output):
            failure = {"step": template.name, "error": "missing-required-receipt"}
            break

    if failure is not None:
        for template in templates:
            if template.name != "cleanup" or any(
                record.name == template.name for record in records
            ):
                continue
            argv = render_step_argv(template.argv, values)
            result = command_runner(argv, cwd=repo_root, timeout=timeout)
            observed_output = f"{result.stdout}\n{result.stderr}"
            records.append(
                StepRecord(
                    name=template.name,
                    argv=argv,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    artifact_identities=extract_artifact_identities(observed_output),
                    session_identity=extract_session_id(observed_output),
                    publication_receipt=extract_publication_receipt(observed_output),
                )
            )

    report = WorkflowReport(
        outcome="failed" if failure else "complete",
        steps=tuple(records),
        failure=failure,
    )
    _write_evidence(
        evidence_root=resolved_evidence,
        report=report,
        probe=probe,
    )
    return report


def build_parser() -> argparse.ArgumentParser:
    """Build the parser for the documented acceptance-criterion 7 command."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="collect one released clean-host evidence run")
    run.add_argument("--require-clean-host", action="store_true")
    run.add_argument("--release-manifest", type=Path, required=True)
    run.add_argument("--install-root", type=Path, required=True)
    run.add_argument("--fixture-repository", type=Path, required=True)
    run.add_argument("--fixture-issue", type=int, default=ISSUE_NUMBER)
    run.add_argument("--evidence-root", type=Path, default=DEFAULT_EVIDENCE_ROOT)
    run.add_argument("--steps-file", type=Path, help="replace the default step list")
    run.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="maximum seconds for each command (default: %(default)s)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the issue-specific evidence CLI."""
    args = build_parser().parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    report = run_workflow(
        manifest=args.release_manifest,
        install_root=args.install_root,
        fixture_repository=args.fixture_repository,
        fixture_issue=args.fixture_issue,
        evidence_root=args.evidence_root,
        repo_root=repo_root,
        command_runner=_run_command,
        host_probe=observe_host,
        require_clean_host=args.require_clean_host,
        steps_file=args.steps_file,
        timeout=args.timeout,
    )
    print(json.dumps({"outcome": report.outcome, "failure": report.failure}))
    return 0 if report.outcome == "complete" else 1


if __name__ == "__main__":
    sys.exit(boundary_main(main, sys.argv[1:]))
