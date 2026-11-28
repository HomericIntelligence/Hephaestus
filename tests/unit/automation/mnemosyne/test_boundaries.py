"""Static boundary guards for the Mnemosyne component."""

from __future__ import annotations

import ast
from pathlib import Path

_COMPONENT = Path(__file__).resolve().parents[4] / "hephaestus" / "automation" / "mnemosyne"


def _imported_hephaestus_modules(path: Path) -> set[str]:
    """Return every ``hephaestus.*`` module referenced by one source file."""
    modules: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("hephaestus."):
                modules.add(node.module)
            elif node.level and node.module:
                modules.add(f"relative:{node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("hephaestus."):
                    modules.add(alias.name)
    return modules


def _component_sources() -> list[Path]:
    return sorted(_COMPONENT.glob("*.py"))


def test_mnemosyne_has_no_pipeline_imports() -> None:
    """No component module imports the automation pipeline, directly or relatively."""
    offenders = {
        str(path.relative_to(_COMPONENT)): sorted(
            name
            for name in _imported_hephaestus_modules(path)
            if name.startswith("hephaestus.automation.pipeline") or name.startswith("relative:")
        )
        for path in _component_sources()
    }
    offenders = {name: values for name, values in offenders.items() if values}
    assert offenders == {}


def test_preparation_imports_node_validator_one_way() -> None:
    """Preparation consumes the Node validator; the validator never consumes mnemosyne."""
    imported = _imported_hephaestus_modules(_COMPONENT / "preparation.py")
    assert "hephaestus.automation.node_validator.runtime" in imported
    assert "hephaestus.automation.mnemosyne.validator_dependencies" in imported

    validator = _COMPONENT.parent / "node_validator"
    for path in sorted(validator.glob("*.py")):
        assert not any(
            name.startswith("hephaestus.automation.mnemosyne")
            for name in _imported_hephaestus_modules(path)
        )


def test_component_initializer_has_no_runtime_imports() -> None:
    """The package initializer stays free of import statements."""
    assert _imported_hephaestus_modules(_COMPONENT / "__init__.py") == set()
