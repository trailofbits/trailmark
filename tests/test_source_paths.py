"""Persisted roots resolve evidence without parsing context or live source files."""

from __future__ import annotations

from pathlib import Path

import pytest

from trailmark.models.graph import CodeGraph
from trailmark.models.source_paths import source_path_key, source_roots
from trailmark.parse import parse_file

pytestmark = pytest.mark.mutation_fast


def test_named_roots_use_manifest_file_ownership_when_they_overlap(tmp_path: Path) -> None:
    root = tmp_path / "app"
    dependency = root / "vendor"
    path = dependency / "same.py"
    graph = CodeGraph(
        root_path=str(root),
        source_policy={
            "roots": [{"name": "app", "path": str(root)}, {"name": "dep", "path": str(dependency)}],
            "files": [{"root": "dep", "path": str(path)}],
        },
    )
    assert not path.exists()
    assert source_path_key(graph, str(path)) == ("dep", "same.py")
    assert source_path_key(graph, str(root / "same.py")) == ("app", "same.py")
    assert source_path_key(graph, str(root / "sub/../same.py")) == ("app", "same.py")


def test_primary_and_single_file_roots_do_not_need_live_files(tmp_path: Path) -> None:
    path = tmp_path / "missing.py"
    graph = CodeGraph(root_path=str(tmp_path))
    assert source_roots(graph) == (("root", tmp_path),)
    assert source_path_key(graph, str(path)) == ("root", "missing.py")
    graph.root_path = str(path)
    assert source_path_key(graph, str(path)) == ("root", "missing.py")


def test_single_file_call_receipts_supply_missing_root_metadata(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    path.write_text("def target(): pass\ndef caller(): target()\n")
    graph = parse_file(str(path))
    graph.root_path = ""
    path.unlink()
    assert source_path_key(graph, str(path)) == ("root", "app.py")


def test_unrooted_relative_paths_remain_distinct_and_external_paths_fail(tmp_path: Path) -> None:
    graph = CodeGraph()
    assert source_roots(graph) == ()
    assert source_path_key(graph, "one/app.py") == ("root", "one/app.py")
    assert source_path_key(graph, "two/app.py") == ("root", "two/app.py")
    for path in (str(tmp_path / "app.py"), "../app.py"):
        with pytest.raises(ValueError, match="outside the graph's recorded roots"):
            source_path_key(graph, path)
    graph.root_path = str(tmp_path / "inside")
    with pytest.raises(ValueError, match="outside the graph's recorded roots"):
        source_path_key(graph, str(tmp_path / "outside.py"))
