"""Regression tests for package dependency metadata."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement


def test_tree_sitter_excludes_point_lifetime_regression() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    requirements = [Requirement(value) for value in pyproject["project"]["dependencies"]]
    tree_sitter = next(
        requirement for requirement in requirements if requirement.name == "tree-sitter"
    )
    assert "0.25.2" in tree_sitter.specifier
    assert "0.26.0" not in tree_sitter.specifier
    assert "0.26.1" in tree_sitter.specifier
    assert "0.27.0" in tree_sitter.specifier
    assert "0.28.0" not in tree_sitter.specifier


def test_tree_sitter_language_pack_requires_current_grammar_and_read_only_cache_support() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    requirements = (Requirement(dep) for dep in pyproject["project"]["dependencies"])
    versions = next(
        dep.specifier for dep in requirements if dep.name == "tree-sitter-language-pack"
    )
    assert "1.25.1" not in versions
    assert "1.25.2" in versions
    assert "2.2.0" in versions
    assert "2.3.0" not in versions
    assert "3.0.0" not in versions
