"""Job-local compilation must preserve the pinned loader and fresh processes."""

from __future__ import annotations

import ast
import json
import os
import runpy
import subprocess
import sys
from collections.abc import Iterator
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import Mock

import pytest
from pytest_gremlins import plugin
from pytest_gremlins.instrumentation.transformer import transform_source

from tests.mutation_precompile import _compile, precompile

pytestmark = pytest.mark.mutation_infrastructure


@pytest.fixture
def compiled(tmp_path: Path) -> Iterator[tuple[dict[str, Any], dict[str, Any], str]]:
    target = tmp_path / "target.py"
    target.write_text("def checked():\n    return True\n")
    gremlins, tree = transform_source(target.read_text(), str(target))
    directory = plugin._write_instrumented_sources({str(target): tree}, tmp_path)
    try:
        assert precompile(directory) == 1
        (entry,) = json.loads((directory / "sources.json").read_text()).values()
        bootstrap = runpy.run_path(str(directory / "gremlin_bootstrap.py"))
        yield bootstrap, entry, gremlins[0].gremlin_id
    finally:
        plugin._cleanup_instrumented_dir(directory)


def test_job_code_reads_active_mutation_on_every_import(
    compiled: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap, entry, mutant = compiled
    loader = bootstrap["GremlinLoader"](entry["tree"], None, source=entry["source"])
    loader._unpickle_tree = Mock(side_effect=AssertionError("compiled module was not used"))
    for active, expected in (("", True), (mutant, False), ("", True)):
        monkeypatch.setenv("ACTIVE_GREMLIN", active)
        module = ModuleType("target")
        module.__spec__ = ModuleSpec("target", loader, origin=entry["origin"])
        loader.exec_module(module)
        assert module.checked() is expected
        assert module.checked.__code__.co_filename == entry["origin"]


@pytest.mark.parametrize("case", ["rewrite", "origin", "tree", "missing", "damaged", "flags"])
def test_misses_use_the_original_loader(
    compiled: tuple, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    bootstrap, entry, _ = compiled
    origin = entry["origin"]
    path = Path(bootstrap["_job_entries"][origin][0])
    if case == "flags":
        monkeypatch.setitem(sys._xoptions, "different", True)
        bootstrap = runpy.run_path(str(path.parent / "gremlin_bootstrap.py"))
    if case == "origin":
        origin += ".alias"
    if case == "tree":
        entry["tree"] = plugin._encode_tree(ast.parse("x = 42"))
    if case == "missing":
        path.unlink()
    if case == "damaged":
        path.write_bytes(b"invalid code")
    loader = bootstrap["GremlinLoader"](entry["tree"], None, source=entry["source"])
    loader._original_loader_is_rewrite_hook = Mock(return_value=case == "rewrite")
    loader._rewrite_asserts = Mock()
    loader._unpickle_tree = Mock(wraps=loader._unpickle_tree)
    module = ModuleType("target")
    module.__spec__ = ModuleSpec("target", loader, origin=origin)
    loader.exec_module(module)
    loader._unpickle_tree.assert_called_once_with(entry["tree"])
    assert loader._rewrite_asserts.called == (case == "rewrite")


def test_missing_unusable_and_warning_trees_are_never_cached() -> None:
    assert _compile("absent.py", None) is None
    assert _compile("broken.py", "damaged") is None
    warning = plugin._encode_tree(ast.parse("x = value is 123"))
    assert _compile("warning.py", warning) is None


def test_precompilation_preserves_selection_outcomes_and_controls(tmp_path: Path) -> None:
    (tmp_path / "target.py").write_text("def positive(x):\n    return x > 0\n")
    (tmp_path / "test_target.py").write_text(
        "from target import positive\n"
        "def test_positive(): assert positive(2)\n"
        "def test_other(): pass\n"
    )
    results = []
    for enabled in ("0", "1"):
        directory = tmp_path / "coverage" / enabled
        run = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(Path(__file__).with_name("run_mutations.py")),
                "--test-group=full",
                "--targets=target.py",
                f"--report-dir={directory}",
                "test_target.py",
            ],
            cwd=tmp_path,
            env={**os.environ, "TRAILMARK_MUTATION_PRECOMPILE": enabled},
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stdout + run.stderr
        assert ("Precompiled 1 instrumented modules" in run.stdout) == (enabled == "1")
        report = json.loads((directory / "gremlins.json").read_text())
        controls = json.loads((directory / "prefix-summary.json").read_text())
        assert controls["distinct_prefix_controls"] == 1
        assert {r["status"] for r in report["results"]} == {"zapped", "survived"}
        results.append(
            {
                row["gremlin_id"]: (row["selected_tests"], row["status"], row.get("killing_test"))
                for row in report["results"]
            }
        )
    assert results[0] == results[1]
