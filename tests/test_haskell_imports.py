"""Imported applications must use the declared module and visible names."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory

_API = "module Lib.Api (run, other) where\nrun x = x\nother x = x\nsecret x = x\n"


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("declaration", "call"),
    [
        ("qualified Lib.Api as Q", "Q.run x"),
        ("Lib.Api qualified as Q", "Q.run x"),
        ("Lib.Api (run)", "Lib.Api.run x"),
        ("Lib.Api as Q hiding (other)", "Q.run x"),
    ],
)
def test_qualified_application_selects_exported_value_by_module_header(
    tmp_path: Path, declaration: str, call: str
) -> None:
    (tmp_path / "implementation.hs").write_text(_API)
    (tmp_path / "main.hs").write_text(f"module Main where\nimport {declaration}\nrun x = {call}\n")
    graph = parse_directory(str(tmp_path), language="auto")
    imports = [e for e in graph.edges if e.kind == EdgeKind.IMPORTS]
    assert [(e.source_id, e.target_id) for e in imports] == [("main", "implementation")]
    assert imports[0].location is not None and imports[0].location.start_line == 2
    site = next(e for e in graph.edges if e.source_id == "main:run" and e.kind == EdgeKind.CALLS)
    assert site.target_id == "implementation:run"
    assert site.confidence == EdgeConfidence.INFERRED
    assert site.location is not None and site.location.start_line == 3


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("declaration", "callee"),
    [
        ("qualified Lib.Api as Q", "run"),
        ("qualified Lib.Api as Q", "Lib.Api.run"),
        ("qualified Lib.Api as Q", "Q.secret"),
        ("Lib.Api (other)", "run"),
        ("Lib.Api hiding (run)", "run"),
        ("Lib.Api hiding (run)", "Lib.Api.run"),
        ("Lib.Api as Q (other)", "Q.run"),
        ("Lib.Api as Q", "secret"),
        ("qualified Lib.Api as Q\nimport qualified Other as Q", "Q.run"),
        ('qualified "external" Lib.Api as Q', "Q.run"),
    ],
)
def test_unavailable_qualified_or_hidden_values_do_not_leak_through_name_lookup(
    tmp_path: Path, declaration: str, callee: str
) -> None:
    (tmp_path / "implementation.hs").write_text(_API)
    (tmp_path / "main.hs").write_text(
        f"module Main where\nimport {declaration}\nentry x = {callee} x\n"
    )
    graph = parse_directory(str(tmp_path), language="haskell")
    site = next(e for e in graph.edges if e.source_id == "main:entry" and e.kind == EdgeKind.CALLS)
    assert graph.nodes[site.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_duplicate_module_headers_are_ambiguous(tmp_path: Path) -> None:
    for file in ("one.hs", "two.hs"):
        (tmp_path / file).write_text(_API)
    (tmp_path / "main.hs").write_text(
        "module Main where\nimport qualified Lib.Api as Q\nentry x = Q.run x\n"
    )
    graph = parse_directory(str(tmp_path), language="haskell")
    assert not any(e.kind == EdgeKind.IMPORTS for e in graph.edges)
    site = next(e for e in graph.edges if e.source_id == "main:entry" and e.kind == EdgeKind.CALLS)
    assert graph.nodes[site.target_id].kind == NodeKind.PROXY
