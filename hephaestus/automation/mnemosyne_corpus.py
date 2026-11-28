"""Compatibility re-export for :mod:`hephaestus.automation.mnemosyne.corpus`."""

from __future__ import annotations

from hephaestus.automation.mnemosyne.corpus import (
    GitRunner,
    MnemosyneCorpusError,
    MnemosyneCorpusResult,
    MnemosyneSkillBlock,
    SkillSelection,
    read_selected_skill_corpus,
)

__all__ = [
    "GitRunner",
    "MnemosyneCorpusError",
    "MnemosyneCorpusResult",
    "MnemosyneSkillBlock",
    "SkillSelection",
    "read_selected_skill_corpus",
]
