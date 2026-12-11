#!/usr/bin/env python3
"""Hermetic behavior tests for the issue 3062 end-to-end evidence runner."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "codex_adapter_e2e_3062.py"


def _load_runner() -> ModuleType:
    """Load the runner module from its path so tests need no installed script."""
    spec = importlib.util.spec_from_file_location("codex_adapter_e2e_3062", _SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load the issue 3062 evidence runner")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FakeRunner:
    """Record calls and replay observed command results without a real host."""

    def __init__(self, results: dict[str, tuple[int, str, str]]) -> None:
        self.results = results
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
    ) -> Any:
        del cwd, timeout
        self.calls.append(argv)
        code, stdout, stderr = self.results[argv[0]]
        return _load_runner().CommandResult(argv, code, stdout, stderr)


def _clean_probe() -> Any:
    runner = _load_runner()
    return runner.HostProbe(
        machine="arm64",
        system="darwin",
        supported_build=True,
        podman_executable=None,
        podman_receipts=(),
        machine_config_paths=(),
        adapter_paths=(),
    )


def _prepare_repo(tmp_path: Path) -> Path:
    """Create the observed repository directories used by workflow tests."""
    repo_root = tmp_path / "repo"
    (repo_root / "build").mkdir(parents=True)
    (repo_root / "fixture").mkdir()
    (repo_root / "build" / "manifest.json").write_text("{}\n", encoding="utf-8")
    return repo_root


def test_render_step_argv_substitutes_every_placeholder() -> None:
    """Step templates substitute only declared values."""
    runner = _load_runner()
    template = ("install", "--manifest", "{manifest}", "--root", "{install_root}")
    rendered = runner.render_step_argv(
        template,
        {"manifest": "/build/manifest.json", "install_root": "/build/root"},
    )
    assert rendered == ("install", "--manifest", "/build/manifest.json", "--root", "/build/root")


def test_render_step_argv_rejects_unknown_placeholder() -> None:
    """An undeclared placeholder fails closed instead of reaching a host."""
    runner = _load_runner()
    with pytest.raises(runner.EvidenceError):
        runner.render_step_argv(("run", "{session_id}"), {"manifest": "unused"})


def test_extract_artifact_identities_keeps_only_observed_digests() -> None:
    """Artifact identities come from command output and are deduplicated."""
    runner = _load_runner()
    stdout = "wrote sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
    stdout += "archive bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n"
    stdout += "wrote sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
    assert runner.extract_artifact_identities(stdout) == (
        "sha256:" + "a" * 64,
        "b" * 64,
    )


def test_extract_session_id_returns_none_without_observed_value() -> None:
    """The runner does not invent a session identity when none is observed."""
    runner = _load_runner()
    assert runner.extract_session_id("no session in this output") is None
    assert runner.extract_session_id("session=7f3a1c2e-4b5d-6a7f-8c9d-0e1f2a3b4c5d") == (
        "7f3a1c2e-4b5d-6a7f-8c9d-0e1f2a3b4c5d"
    )


def test_extract_publication_receipt_keeps_observed_pull_request() -> None:
    """A host publication receipt is recorded only when a command reports it."""
    runner = _load_runner()
    stdout = "created https://github.com/HomericIntelligence/Hephaestus/pull/3062\n"
    assert runner.extract_publication_receipt(stdout) == (
        "https://github.com/HomericIntelligence/Hephaestus/pull/3062"
    )


def test_validate_evidence_root_requires_repository_build_directory(tmp_path: Path) -> None:
    """Evidence stays inside the repository build tree."""
    runner = _load_runner()
    repo_root = _prepare_repo(tmp_path)
    good = repo_root / "build" / "evidence" / "codex-adapter-3062"
    assert runner.validate_evidence_root(good, repo_root) == good
    with pytest.raises(runner.EvidenceError):
        runner.validate_evidence_root(tmp_path / "outside", repo_root)


def test_run_workflow_records_observed_output_and_stops_on_failure(tmp_path: Path) -> None:
    """A failing command stops the sequence and its output is the only evidence."""
    runner = _load_runner()
    repo_root = _prepare_repo(tmp_path)
    evidence_root = repo_root / "build" / "evidence" / "codex-adapter-3062"

    def fake_runner(argv: tuple[str, ...], *, cwd: Path, timeout: float) -> Any:
        del cwd, timeout
        if "Review the implementation" in " ".join(argv):
            return runner.CommandResult(argv, 1, "review refused", "review failed")
        return runner.CommandResult(argv, 0, "ok", "")

    calls: list[tuple[str, ...]] = []

    def recording_runner(argv: tuple[str, ...], *, cwd: Path, timeout: float) -> Any:
        calls.append(argv)
        return fake_runner(argv, cwd=cwd, timeout=timeout)

    report = runner.run_workflow(
        manifest=repo_root / "build" / "manifest.json",
        install_root=repo_root / "build" / "install-root",
        fixture_repository=repo_root / "fixture",
        fixture_issue=3062,
        evidence_root=evidence_root,
        repo_root=repo_root,
        command_runner=recording_runner,
        host_probe=lambda **_: _clean_probe(),
    )
    assert report.outcome == "failed"
    assert report.failure["step"] == "review"
    assert any("remove" in call for call in calls), "failed runs must still clean state"
    steps = json.loads((evidence_root / "run.json").read_text(encoding="utf-8"))["steps"]
    review = next(step for step in steps if step["name"] == "review")
    assert review["stdout"] == "review refused"
    assert review["stderr"] == "review failed"
    assert review["returncode"] == 1


def test_run_workflow_threads_observed_session_id_into_resume(tmp_path: Path) -> None:
    """Accepted remediation resumes the session that implementation observed."""
    runner = _load_runner()
    repo_root = _prepare_repo(tmp_path)

    def fake_runner(argv: tuple[str, ...], *, cwd: Path, timeout: float) -> Any:
        del cwd, timeout
        if argv[0] == "opencode" and "implement" in " ".join(argv).lower():
            return runner.CommandResult(
                argv,
                0,
                "session=7f3a1c2e-4b5d-6a7f-8c9d-0e1f2a3b4c5d\n",
                "",
            )
        return runner.CommandResult(argv, 0, "ok", "")

    report = runner.run_workflow(
        manifest=repo_root / "build" / "manifest.json",
        install_root=repo_root / "build" / "install-root",
        fixture_repository=repo_root / "fixture",
        fixture_issue=3062,
        evidence_root=repo_root / "build" / "evidence" / "codex-adapter-3062",
        repo_root=repo_root,
        command_runner=fake_runner,
        host_probe=lambda **_: _clean_probe(),
    )
    assert report.outcome == "complete"
    resume = next(step for step in report.steps if step.name == "accepted-remediation-resume")
    assert "7f3a1c2e-4b5d-6a7f-8c9d-0e1f2a3b4c5d" in resume.argv


def test_run_workflow_fails_closed_on_a_dirty_host(tmp_path: Path) -> None:
    """An unclean host blocks all workflow commands before any install."""
    runner = _load_runner()
    repo_root = _prepare_repo(tmp_path)
    fake = _FakeRunner({})
    dirty = runner.HostProbe(
        machine="arm64",
        system="darwin",
        supported_build=True,
        podman_executable="/usr/bin/podman",
        podman_receipts=(),
        machine_config_paths=(),
        adapter_paths=(),
    )
    with pytest.raises(runner.EvidenceError, match="unclean host"):
        runner.run_workflow(
            manifest=repo_root / "build" / "manifest.json",
            install_root=repo_root / "build" / "install-root",
            fixture_repository=repo_root / "fixture",
            fixture_issue=3062,
            evidence_root=repo_root / "build" / "evidence" / "codex-adapter-3062",
            repo_root=repo_root,
            command_runner=fake,
            host_probe=lambda **_: dirty,
        )
    assert fake.calls == []


def test_run_workflow_refuses_to_run_without_clean_host_requirement(tmp_path: Path) -> None:
    """The runner never proceeds when the clean-host requirement is absent."""
    runner = _load_runner()
    repo_root = _prepare_repo(tmp_path)
    with pytest.raises(runner.EvidenceError, match="--require-clean-host"):
        runner.run_workflow(
            manifest=repo_root / "build" / "manifest.json",
            install_root=repo_root / "build" / "install-root",
            fixture_repository=repo_root / "fixture",
            fixture_issue=3062,
            evidence_root=repo_root / "build" / "evidence" / "codex-adapter-3062",
            repo_root=repo_root,
            command_runner=_FakeRunner({}),
            host_probe=lambda **_: _clean_probe(),
            require_clean_host=False,
        )


def test_host_probe_observes_local_machine_and_adapter_state(tmp_path: Path, monkeypatch) -> None:
    """The default probe detects every local Podman and adapter state location."""
    runner = _load_runner()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"host": {"supported_builds": ["test-host-build"]}}), encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    state_paths = (
        tmp_path / ".config" / "containers" / "podman" / "machine",
        tmp_path / ".local" / "share" / "containers" / "podman",
        tmp_path / ".codex",
    )
    for path in state_paths:
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runner.platform, "machine", lambda: "arm64", raising=False)

    class ObservedCommand:
        def __init__(self, text: str) -> None:
            self.stdout = text
            self.stderr = ""
            self.returncode = 0

    def fake_run(argv: list[str], **_kwargs: Any) -> Any:
        output = "test-host-build" if "buildVersion" in argv[-1] else ""
        return ObservedCommand(output)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)

    probe = runner.observe_host(install_root=tmp_path / "install", manifest=manifest)

    assert probe.supported_build is True
    assert any("podman/machine" in path for path in probe.machine_config_paths)
    assert probe.machine_config_paths[-1].endswith("/.local/share/containers/podman")
    assert any(path.endswith("/.codex") for path in probe.adapter_paths)
    assert probe.unclean_findings


def test_build_parser_accepts_the_documented_run_command() -> None:
    """The documented acceptance-criterion 7 command parses without extra flags."""
    runner = _load_runner()
    args = runner.build_parser().parse_args(
        [
            "run",
            "--require-clean-host",
            "--release-manifest",
            "build/manifest.json",
            "--install-root",
            "build/install-root",
            "--fixture-repository",
            "build/fixture",
            "--fixture-issue",
            "3062",
            "--evidence-root",
            "build/evidence/codex-adapter-3062",
        ]
    )
    assert args.command == "run"
    assert args.require_clean_host is True
    assert args.fixture_issue == 3062
