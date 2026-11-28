"""Static boundary guards for the Node validator component."""

from __future__ import annotations

import ast
from pathlib import Path

_COMPONENT = Path(__file__).resolve().parents[4] / "hephaestus" / "automation" / "node_validator"
_ALLOWED_HOST_IMPORTS = {"hephaestus.automation.athena_jobs"}


def _imported_hephaestus_modules(path: Path) -> set[str]:
    """Return every ``hephaestus.*`` module referenced by one source file."""
    modules: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("hephaestus.")
        ):
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("hephaestus."):
                    modules.add(alias.name)
    return modules


def test_node_validator_host_imports() -> None:
    """The component imports only stdlib plus the neutral delivery exception."""
    imported: set[str] = set()
    for path in sorted(_COMPONENT.glob("*.py")):
        imported.update(
            name
            for name in _imported_hephaestus_modules(path)
            if not name.startswith("hephaestus.automation.node_validator")
        )
    assert imported == _ALLOWED_HOST_IMPORTS


def test_no_reverse_node_to_mnemosyne_import() -> None:
    """The component never imports the hosting adapter."""
    for path in sorted(_COMPONENT.glob("*.py")):
        assert not any(
            name.startswith("hephaestus.automation.mnemosyne")
            for name in _imported_hephaestus_modules(path)
        )


def test_component_initializer_has_no_runtime_imports() -> None:
    """The package initializer stays free of import statements."""
    assert _imported_hephaestus_modules(_COMPONENT / "__init__.py") == set()
