"""Compatibility re-export for :mod:`hephaestus.automation.mnemosyne.validator_dependencies`."""

from __future__ import annotations

from hephaestus.automation.mnemosyne.validator_dependencies import (
    PreparedDependencies,
    Runner,
    bound_inputs,
    prepare_dependencies,
    run_learning_subprocess,
)

__all__ = [
    "PreparedDependencies",
    "Runner",
    "bound_inputs",
    "prepare_dependencies",
    "run_learning_subprocess",
]
