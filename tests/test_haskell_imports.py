"""Imported applications must use the declared module and visible names."""

from pathlib import Path

import pytest

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.nodes import CodeUnit, NodeKind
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


def _entry(tmp_path: Path, declaration: str) -> tuple[CodeEdge, CodeUnit]:
    (tmp_path / "main.hs").write_text(f"module Main where\n{declaration}\nentry x = run x\n")
    graph = parse_directory(str(tmp_path), language="auto")
    assert not graph.parse_diagnostics
    (site,) = (e for e in graph.edges if e.source_id == "main:entry" and e.kind == EdgeKind.CALLS)
    assert site.location is not None
    assert (site.location.start_line, site.location.start_col) == (3 + declaration.count("\n"), 10)
    return site, graph.nodes[site.target_id]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "declaration",
    [
        "import Lib.Api (run)",
        "import Lib.Api as Q",
        "import Lib.Api hiding (other)",
        "import Lib.Api (run)\nimport Lib.Api (run)",
        "import Lib.Api\nimport Other",
        "import Data.List\nimport Lib.Api (run)",
        "import Lib.Api\nimport qualified Other",
        "import Other hiding (run)\nimport Lib.Api",
        "import Other (other)\nimport Lib.Api (run)",
    ],
)
def test_unqualified_import_ignores_unrelated_values(tmp_path: Path, declaration: str) -> None:
    (tmp_path / "implementation.hs").write_text(_API)
    (tmp_path / "other.hs").write_text("module Other (other) where\nother x = x\nrun x = x\n")
    for extra in ("", "run x = x\n"):
        (tmp_path / "decoy.hs").write_text("module Decoy where\n" + extra)
        site, target = _entry(tmp_path, declaration)
        assert target.id == "implementation:run"
        assert site.confidence == EdgeConfidence.INFERRED
        assert not dict(site.attributes).get("binding_blocked")


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "declaration",
    [
        "",
        "import Lib.Api (other)",
        "import Lib.Api hiding (run)",
        "import qualified Lib.Api",
        "import Missing (run)",
        'import "external" Lib.Api (run)',
        "import Lib.Api\nimport Missing (run)",
        "import Lib.Api\nimport Other",
        "import Other (run)\nimport Lib.Api (run)",
        "import Lib.Api\nimport Reexport (run)",
    ],
)
def test_missing_hidden_or_competing_values_stay_unresolved(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / "implementation.hs").write_text(_API)
    if "Other" in declaration:
        (tmp_path / "other.hs").write_text("module Other where\nrun x = x\n")
    if "Reexport" in declaration:
        (tmp_path / "reexport.hs").write_text("module Reexport (run) where\nimport Missing\n")
    site, target = _entry(tmp_path, declaration)
    assert target.kind == NodeKind.PROXY
    assert site.confidence == EdgeConfidence.UNCERTAIN


@pytest.mark.mutation_fast
def test_repeated_header_blocks_a_unique_spelling(tmp_path: Path) -> None:
    (tmp_path / "implementation.hs").write_text(_API)
    (tmp_path / "also.hs").write_text("module Lib.Api where\nother x = x\n")
    _, target = _entry(tmp_path, "import Lib.Api (run)")
    assert target.kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_imported_operator_and_lexical_shadow_have_distinct_owners(tmp_path: Path) -> None:
    (tmp_path / "lib.hs").write_text("module Lib ((.*.), run) where\nx .*. y = x\nrun x = x\n")
    (tmp_path / "other.hs").write_text("module Other where\nx .*. y = y\nrun x = x\n")
    (tmp_path / "main.hs").write_text(
        "module Main where\nimport Lib ((.*.), run)\nimport qualified Lib as Q\n"
        "entry x = x .*. 7\napply run = run 7\n"
        "qualifiedOp x = x Q..*. 7\n"
        "local x = run x where run y = y\nuse x = x `run` 7\n"
    )
    graph = parse_directory(str(tmp_path), language="haskell")
    assert not graph.parse_diagnostics
    calls = {e.source_id: e for e in graph.edges if e.kind == EdgeKind.CALLS}
    assert calls["main:entry"].target_id == "lib:.*."
    assert calls["main:qualifiedOp"].target_id == "lib:.*."
    assert graph.nodes[calls["main:apply"].target_id].kind == NodeKind.PROXY
    assert calls["main:local"].target_id == "main:local.run"
    assert calls["main:local"].confidence == EdgeConfidence.CERTAIN
    assert calls["main:use"].target_id == "lib:run"
