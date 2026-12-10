#!/usr/bin/env python3
"""Shared test fixtures for Hephaestus tests."""

import contextlib
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

# Repository policy requires generated files to live under build/. Hypothesis
# consults this environment variable lazily when it first opens its storage,
# so set the suite-wide location before importing test modules.
os.environ["HYPOTHESIS_STORAGE_DIRECTORY"] = str(
    Path(__file__).resolve().parents[1] / "build" / ".hypothesis"
)

_PRECOMMIT_TEST_DIRECTORIES = {
    "tests/unit/benchmarks",
    "tests/unit/cli",
    "tests/unit/config",
    "tests/unit/datasets",
    "tests/unit/discovery",
    "tests/unit/io",
    "tests/unit/logging",
    "tests/unit/markdown",
    "tests/unit/observability",
    "tests/unit/prompts",
    "tests/unit/resilience",
    "tests/unit/system",
    "tests/unit/utils",
    "tests/unit/validation",
    "tests/unit/version",
}
_PRECOMMIT_TEST_FILES = {
    "tests/unit/agents/test_frontmatter.py",
    "tests/unit/agents/test_loader.py",
    "tests/unit/agents/test_model_selection.py",
    "tests/unit/agents/test_runtime.py",
    "tests/unit/ci/test_precommit.py",
    "tests/unit/ci/test_pytest_control_options.py",
    "tests/unit/ci/test_workflows.py",
    "tests/integration/test_gh_trace_id_propagation.py",
    "tests/integration/test_logging_interaction.py",
    "tests/integration/test_package_import.py",
}


def _is_precommit_test(item: pytest.Item) -> bool:
    """Return True when an item belongs to the fast smoke selection."""
    item_path = getattr(item, "path", None)
    if item_path is None:
        return False
    relative_path = item_path.relative_to(Path(__file__).resolve().parents[1]).as_posix()
    return relative_path in _PRECOMMIT_TEST_FILES or any(
        relative_path.startswith(f"{directory}/") for directory in _PRECOMMIT_TEST_DIRECTORIES
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register explicit controls for opt-in and CI-enforced test lanes."""
    group = parser.getgroup("hephaestus", "Hephaestus test controls")
    group.addoption(
        "--run-contract-tests",
        action="store_true",
        help="run authenticated external contract tests",
    )
    group.addoption(
        "--run-contract-agent",
        action="store_true",
        help="run contract tests that invoke an agent and spend model tokens",
    )
    group.addoption(
        "--contract-repo",
        metavar="OWNER/REPOSITORY",
        help="target repository for authenticated GitHub contract tests",
    )
    group.addoption(
        "--contract-model",
        default="",
        metavar="MODEL[:EFFORT]",
        help="agent model for contract tests (default: selected tool configuration)",
    )
    group.addoption(
        "--require-cli",
        action="store_true",
        help="fail instead of skip when an installed console script is missing",
    )
    group.addoption(
        "--require-pi-package-smoke",
        action="store_true",
        help="require live package evidence in the nightly Pi smoke tests",
    )
    group.addoption(
        "--require-codex-podman-host",
        action="store_true",
        help="fail instead of skip when the Codex Podman real-host lane is not ready",
    )
    group.addoption(
        "--codex-adapter-release-manifest",
        type=Path,
        metavar="PATH",
        help="signed release manifest for the Codex Podman adapter host tests",
    )
    group.addoption(
        "--codex-adapter-install-root",
        type=Path,
        metavar="PATH",
        help="owner-only install root for the Codex Podman adapter host tests",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register the opt-in real-host marker for strict-marker runs."""
    config.addinivalue_line(
        "markers",
        "codex_podman_host: requires a clean bare-metal Apple Silicon host and "
        "--require-codex-podman-host",
    )


def _git_supports_path_format() -> bool:
    """Return True when host git understands ``rev-parse --path-format``.

    Probed from this checkout so ``--show-toplevel`` has a repository to
    operate on. Output must be exactly one line holding the absolute
    toplevel: capable git resolves the flag, while pre-2.31 git silently
    echoes the unknown argument as an extra stdout line with exit 0.
    """
    repo_root = Path(__file__).resolve().parents[1]
    probe = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
        cwd=repo_root,
    )
    if probe.returncode != 0:
        return False
    lines = probe.stdout.splitlines()
    return len(lines) == 1 and Path(lines[0]).resolve() == repo_root.resolve()


def _git_supports_worktree_list_z() -> bool:
    """Return True when host git supports NUL-delimited worktree inventory."""
    repo_root = Path(__file__).resolve().parents[1]
    probe = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        capture_output=True,
        text=True,
        check=False,
        cwd=repo_root,
    )
    return probe.returncode == 0


@pytest.fixture(scope="session")
def require_git_path_format() -> None:
    """Skip when host git lacks ``--path-format=absolute`` (git >= 2.31).

    Production helpers (worktree metadata resolution, CI build-context
    assembly) pass ``--path-format=absolute`` to ``git rev-parse``. On hosts
    running older git those invocations fail outright — a host capability
    gap, not a product defect — so affected tests skip instead of failing.
    """
    if not _git_supports_path_format():
        pytest.skip("host git lacks --path-format=absolute (needs git >= 2.31)")


@pytest.fixture(scope="session")
def require_git_worktree_list_z() -> None:
    """Skip when host git lacks NUL-delimited worktree inventory."""
    if not _git_supports_worktree_list_z():
        pytest.skip("host git lacks worktree list --porcelain -z (needs git >= 2.36)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark fast tests and skip contract tests unless explicitly enabled."""
    for item in items:
        if _is_precommit_test(item):
            item.add_marker(pytest.mark.precommit)

    if config.getoption("run_contract_tests"):
        return

    skip = pytest.mark.skip(reason="contract lane is opt-in; pass --run-contract-tests to run")
    for item in items:
        if item.get_closest_marker("contract"):
            item.add_marker(skip)


def codex_host_missing_requirements(
    *,
    system: str,
    machine: str,
    supported_build: bool,
    podman_executable: str | None,
    manifest_present: bool,
    install_root_specified: bool,
    active_state_present: bool,
    podman_receipts: tuple[str, ...] = (),
    machine_config_paths: tuple[str, ...] = (),
    adapter_paths: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Return stable names for every violation of the clean-host contract."""
    missing: list[str] = []
    if system != "darwin":
        missing.append("operating-system-darwin")
    if machine != "arm64":
        missing.append("architecture-arm64")
    if not supported_build:
        missing.append("supported-macos-build")
    if podman_executable:
        missing.append("podman-absent")
    if not manifest_present:
        missing.append("release-manifest")
    if not install_root_specified:
        missing.append("install-root")
    if active_state_present:
        missing.append("adapter-state-absent")
    if podman_receipts:
        missing.append("podman-package-receipt")
    if machine_config_paths:
        missing.append("podman-machine-state")
    if adapter_paths:
        missing.append("adapter-install-state")
    return tuple(missing)


def codex_artifact_missing_requirements(
    *,
    manifest_present: bool,
    wheel_present: bool,
    oci_present: bool,
) -> tuple[str, ...]:
    """Return stable names of every missing released artifact."""
    missing: list[str] = []
    if not manifest_present:
        missing.append("release-manifest")
    if not wheel_present:
        missing.append("adapter-wheel")
    if not oci_present:
        missing.append("oci-archive")
    return tuple(missing)


def codex_gate_decision(missing: tuple[str, ...], *, required: bool) -> str:
    """Return the gate decision for a missing-host lane."""
    if not missing:
        return "pass"
    return "fail" if required else "skip"


def _apply_codex_gate(missing: tuple[str, ...], *, required: bool, lane: str) -> None:
    """Skip or fail a test lane according to the explicit host requirement."""
    decision = codex_gate_decision(missing, required=required)
    if decision == "pass":
        return
    detail = f"{lane} requirements missing: {', '.join(missing)}"
    if decision == "fail":
        pytest.fail(detail)
    pytest.skip(f"{detail}; pass --require-codex-podman-host to require the lane")


def _host_output_if_available(argv: list[str]) -> str:
    """Return one host query's output, or an empty result on an unsupported host."""
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        ).stdout
    except FileNotFoundError:
        return ""


def _codex_supported_build(manifest: Path) -> bool:
    """Return whether this host build is listed in the signed manifest."""
    try:
        payload: Any = json.loads(manifest.read_text(encoding="utf-8"))
        supported: Any = payload.get("host", {}).get("supported_builds", ())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(supported, list) or not supported:
        return False
    try:
        build = subprocess.run(
            ["/usr/bin/sw_vers", "-buildVersion"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
    except FileNotFoundError:
        return False
    return build.returncode == 0 and build.stdout.strip() in supported


@pytest.fixture(scope="session")
def codex_podman_required(pytestconfig: pytest.Config) -> bool:
    """Return whether the real-host lane must fail closed when absent."""
    return bool(pytestconfig.getoption("require_codex_podman_host"))


@pytest.fixture(scope="session")
def codex_adapter_release_manifest(
    pytestconfig: pytest.Config, codex_podman_required: bool
) -> Path:
    """Return the signed release manifest or gate the host lane."""
    option = pytestconfig.getoption("codex_adapter_release_manifest")
    path = Path(option) if option else None
    present = path is not None and path.is_file()
    _apply_codex_gate(
        codex_artifact_missing_requirements(
            manifest_present=present, wheel_present=True, oci_present=True
        ),
        required=codex_podman_required,
        lane="Codex Podman release artifact",
    )
    assert path is not None
    return path


@pytest.fixture(scope="session")
def codex_adapter_artifact_paths(
    codex_adapter_release_manifest: Path, codex_podman_required: bool
) -> dict[str, Path]:
    """Return released wheel and OCI archive paths after checking their digests' assets."""
    from hephaestus.automation.codex_adapter_distribution import parse_release_manifest

    manifest = parse_release_manifest(codex_adapter_release_manifest.read_bytes())
    wheel = codex_adapter_release_manifest.parent / manifest.adapter_wheel_asset
    oci = codex_adapter_release_manifest.parent / manifest.oci_archive_asset
    missing = codex_artifact_missing_requirements(
        manifest_present=True,
        wheel_present=wheel.is_file(),
        oci_present=oci.is_file(),
    )
    _apply_codex_gate(
        missing,
        required=codex_podman_required,
        lane="Codex Podman release artifact",
    )
    return {"wheel": wheel, "oci": oci}


@pytest.fixture(scope="session")
def codex_adapter_install_root(pytestconfig: pytest.Config, codex_podman_required: bool) -> Path:
    """Return the selected install root or gate the host lane.

    A clean host has no install directory yet. The installer creates it, so
    the gate checks only that the operator selected an absolute root.
    """
    option = pytestconfig.getoption("codex_adapter_install_root")
    path = Path(option) if option else None
    present = path is not None and path.is_absolute()
    missing: tuple[str, ...] = () if present else ("install-root",)
    _apply_codex_gate(
        missing,
        required=codex_podman_required,
        lane="Codex Podman host",
    )
    assert path is not None
    return path


@pytest.fixture(scope="session")
def codex_host_command() -> Callable[..., subprocess.CompletedProcess[str]]:
    """Return a fixed-argument, shell-free command boundary for real hosts."""

    def run(
        argv: Sequence[str],
        *,
        timeout: float = 180.0,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
            shell=False,
        )

    return run


@pytest.fixture(scope="session")
def codex_podman_host_gate(
    codex_podman_required: bool,
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> dict[str, Any]:
    """Gate tests that require a clean bare-metal Apple Silicon host."""
    facts: dict[str, Any] = {
        "system": sys.platform,
        "machine": platform.machine().lower(),
        "supported_build": _codex_supported_build(codex_adapter_release_manifest),
        "podman_executable": shutil.which("podman"),
        "manifest_present": codex_adapter_release_manifest.is_file(),
        "install_root_specified": codex_adapter_install_root.is_absolute(),
        "active_state_present": (codex_adapter_install_root / "state" / "active.json").is_file(),
        "podman_receipts": tuple(
            line.strip()
            for line in _host_output_if_available(["/usr/sbin/pkgutil", "--pkgs"]).splitlines()
            if "podman" in line.lower()
        ),
        "machine_config_paths": tuple(
            str(path)
            for path in (
                Path.home() / ".config" / "containers",
                Path.home() / ".local" / "share" / "containers" / "podman",
            )
            if path.exists() or path.is_symlink()
        ),
        "adapter_paths": tuple(
            str(path)
            for path in (
                codex_adapter_install_root,
                Path.home() / ".codex",
                Path.home() / ".config" / "codex",
                Path("/tmp/hephaestus-codex"),
            )
            if path.exists() or path.is_symlink()
        ),
    }
    missing = codex_host_missing_requirements(**facts)
    _apply_codex_gate(missing, required=codex_podman_required, lane="Codex Podman host")
    return facts


@pytest.fixture(scope="session")
def contract_agent_enabled(pytestconfig: pytest.Config) -> bool:
    """Return whether token-spending contract agent tests were requested."""
    return bool(pytestconfig.getoption("run_contract_agent"))


@pytest.fixture(scope="session")
def contract_repo_option(pytestconfig: pytest.Config) -> str | None:
    """Return the explicitly selected contract repository, if any."""
    value = pytestconfig.getoption("contract_repo")
    return str(value).strip() if value else None


@pytest.fixture(scope="session")
def contract_model(pytestconfig: pytest.Config) -> str:
    """Return the selected model for token-spending contract tests."""
    return str(pytestconfig.getoption("contract_model"))


@pytest.fixture(scope="session")
def require_cli(pytestconfig: pytest.Config) -> bool:
    """Return whether missing installed console scripts are test failures."""
    return bool(pytestconfig.getoption("require_cli"))


@pytest.fixture(scope="session")
def require_pi_package_smoke(pytestconfig: pytest.Config) -> bool:
    """Return whether nightly Pi package smoke evidence is required."""
    return bool(pytestconfig.getoption("require_pi_package_smoke"))


@pytest.fixture(autouse=True)
def _agents_authenticated_by_default(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stub agent install+auth resolution suite-wide (#1175).

    A real agent backend (``claude``/``codex``/``pi``) is deliberately NOT
    installed or authenticated in CI/CD — we do not want tests to set up agent
    accounts or spend tokens. But ``resolve_agent`` refuses a selection unless a
    CLI is installed on PATH AND reports authenticated, so every test that
    dispatches a named agent (mocking the actual run_* call) would otherwise hit
    ``RuntimeError: ... not installed / not authenticated`` on an agent-free
    runner. Stub both halves suite-wide:

    * ``is_agent_authenticated`` -> always True.
    * ``resolve_agent`` -> return the requested backend, or ``"claude"`` when the
      caller passed no ``--agent`` — with no PATH probe. This makes the whole
      suite independent of whether an agent binary exists on the runner.

    EXCEPTION: ``tests/unit/agents/test_runtime.py`` tests the resolution
    machinery itself, driving real install+auth detection via patched
    ``shutil.which``/``subprocess.run``. Stubbing it there would short-circuit the
    logic under test, so skip the stub for that module. Other tests that need the
    unauthenticated/uninstalled path can override with their own monkeypatch
    (last-writer-wins).
    """
    if request.module.__name__.endswith(("agents.test_runtime", "agents.test_execution_policy")):
        return
    if request.node.get_closest_marker("contract"):
        return

    def _stub_is_agent_authenticated(
        _agent: str,
        *,
        auth_status_timeout: int = 10,
        pi_dir: Path | None = None,
    ) -> bool:
        del auth_status_timeout, pi_dir
        return True

    monkeypatch.setattr(
        "hephaestus.agents.runtime.is_agent_authenticated",
        _stub_is_agent_authenticated,
    )

    def _stub_resolve_agent(
        agent: str | None,
        *,
        cwd: Path | None = None,
        disable_pi_automation: bool = False,
        auth_status_timeout: int = 10,
        pi_isolation_adapter: str | None = None,
        pi_dir: Path | None = None,
        model_references: tuple[str, ...] | None = None,
    ) -> str:
        del (
            cwd,
            disable_pi_automation,
            auth_status_timeout,
            pi_isolation_adapter,
            pi_dir,
            model_references,
        )
        return agent if agent is not None else "claude"

    # Patch at the runtime module and at every automation module that imported
    # ``resolve_agent`` by value (``from ...runtime import resolve_agent``).
    monkeypatch.setattr("hephaestus.agents.runtime.resolve_agent", _stub_resolve_agent)
    for mod in ("pipeline_cli",):
        target = f"hephaestus.automation.{mod}.resolve_agent"
        # A module that does not import resolve_agent by value has nothing to patch.
        with contextlib.suppress(AttributeError):
            monkeypatch.setattr(target, _stub_resolve_agent)


@pytest.fixture(autouse=True)
def _unknown_github_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Keep the GitHub throttle off the live probe and the machine-wide root.

    The budget path belongs to the tests that drive it with fixed facts. Every
    other test that reaches the throttle must stay deterministic, must not
    start a GitHub request, and must not share the host throttle file. A test
    that needs real budget facts overrides the stub with its own monkeypatch
    (last writer wins), and a test that needs a specific root configures it.
    """
    from hephaestus.git.gh.rate_limit import (
        DEFAULT_GLOBAL_RATE,
        configure_gh_global_throttle,
    )

    configure_gh_global_throttle(
        rate=DEFAULT_GLOBAL_RATE,
        burst=30.0,
        directory=tmp_path / "gh-throttle",
    )
    monkeypatch.setattr(
        "hephaestus.git.gh.rate_limit.gh_rate_limit_budget",
        lambda *_args, **_kwargs: (None, None),
    )
    yield
    configure_gh_global_throttle(rate=DEFAULT_GLOBAL_RATE, burst=30.0, directory=None)


@pytest.fixture
def tmp_config_yaml(tmp_path):
    """Create a temporary YAML config file."""
    config = {
        "database": {
            "host": "localhost",
            "port": 5432,
            "name": "test_db",
        },
        "api": {
            "timeout": 30,
            "retries": 3,
        },
        "debug": True,
    }
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(config))
    return config_file


@pytest.fixture
def tmp_config_json(tmp_path):
    """Create a temporary JSON config file."""
    config = {
        "app": {"name": "test", "version": "1.0"},
        "logging": {"level": "INFO"},
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(config, indent=2))
    return config_file


@pytest.fixture
def tmp_text_file(tmp_path):
    """Create a temporary text file with sample content."""
    content = "Hello, World!\nLine 2\nLine 3\n"
    text_file = tmp_path / "sample.txt"
    text_file.write_text(content)
    return text_file


@pytest.fixture
def tmp_json_data_file(tmp_path):
    """Create a temporary JSON data file."""
    data = {"key": "value", "numbers": [1, 2, 3], "nested": {"a": 1}}
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(data))
    return data_file


@pytest.fixture
def tmp_yaml_data_file(tmp_path):
    """Create a temporary YAML data file."""
    data = {"items": ["a", "b", "c"], "count": 3}
    data_file = tmp_path / "data.yaml"
    data_file.write_text(yaml.dump(data))
    return data_file


@pytest.fixture
def mock_git_repo(tmp_path):
    """Create a minimal fake git repository structure."""
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    return tmp_path


@pytest.fixture
def sample_config():
    """Return a sample in-memory configuration dictionary."""
    return {
        "database": {
            "host": "localhost",
            "port": 5432,
            "credentials": {
                "user": "admin",
                "password": "secret",
            },
        },
        "feature_flags": {
            "new_ui": True,
            "beta_api": False,
        },
    }
