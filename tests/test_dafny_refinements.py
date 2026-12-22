"""Class construction, proof erasure and the relationship to the refinement parent."""

from pathlib import Path

import pytest

from trailmark.models import EdgeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_named_generic_constructor_sites_and_ghost_arguments(tmp_path: Path) -> None:
    (tmp_path / "Types.dfy").write_text(
        "module Types {\n"
        "  class Box<T> {\n"
        "    constructor(value:T, ghost witness:T) {}\n"
        "    constructor Named(value:T) {}\n"
        "    ghost constructor Proof(value:T) {}\n"
        "    method Wrong(value:T) {}\n"
        "  }\n"
        "}\n"
    )
    (tmp_path / "Use.dfy").write_text(
        'include "Types.dfy"\n'
        "module Use { import T = Types\n"
        "  function V(): int { 1 }\n"
        "  method Run() {\n"
        "    var a := new T.Box<int>(V(), V());\n"
        "    var b := new T.Box.Named(V());\n"
        "    var c := new T.Box<int>.Named(V());\n"
        "    var d := new T.Box<int>(witness := V(), value := V());\n"
        "    ghost var e := new T.Box.Proof(V());\n"
        "    ghost var f := new T.Box<int>(V(), V());\n"
        "    var bad := new T.Box.Wrong(V());\n"
        "    var array := new T.Box<int>[1];\n"
        "  }\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "dafny", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [
        (e.location.start_line, graph.nodes[e.target_id].name) for e in calls if e.location
    ] == [
        (5, "<constructor>"),
        (5, "V"),
        (6, "Named"),
        (6, "V"),
        (7, "Named"),
        (7, "V"),
        (8, "<constructor>"),
        (8, "V"),
    ]
    assert any(
        e.kind == EdgeKind.REFERENCES and e.target_id == "Types:Types.Box.Proof"
        for e in graph.edges
    )
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites("Use:Use.Run")
    assert len(sites) == len(calls)
    assert [s["syntax"] for s in sites if s["syntax"].startswith("new ")] == [
        "new T.Box<int>(V(), V())",
        "new T.Box.Named(V())",
        "new T.Box<int>.Named(V())",
        "new T.Box<int>(witness := V(), value := V())",
    ]
    args = next(s["arguments"] for s in sites if "witness" in s["syntax"])
    assert [(a["kind"], a["name"], a["expression"]) for a in args] == [
        ("named", "witness", "V()"),
        ("named", "value", "V()"),
    ]
    assert sites[-1]["location"]["start_col"] == args[1]["location"]["start_col"]
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.call_sites("Use:Use.Run") == sites


def test_refinement_inherits_opened_names_and_preserves_original_contract(tmp_path: Path) -> None:
    (tmp_path / "Model.dfy").write_text(
        "module Support {\n"
        "  trait Base<T> {}\n"
        "  trait Flag {}\n"
        "  class History { ghost constructor() {} }\n"
        "  class Client extends Base<Flag>, Flag { constructor() {} }\n"
        "}\n"
        "abstract module Abstract {\n"
        "  import opened Support\n"
        "  method Build(x:int) requires x > 0\n"
        "  class Record { constructor(x:int) requires x >= 0 }\n"
        "}\n"
    )
    (tmp_path / "Index.dfy").write_text(
        'include "Model.dfy"\n'
        "module Impl refines Abstract {\n"
        "  method Build(x:int) { var c := new Client(); ghost var h := new History(); }\n"
        "  class Record... { constructor(x:int) {} }\n"
        "}\n"
        "module Neighbor { method Wrong() { var c := new Client(); } }\n"
    )
    graph = parse_directory(str(tmp_path), "dafny", strict=True)
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS} == {
        ("Index:Impl.Build", "Model:Support.Client.<constructor>")
    }
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.INHERITS} == {
        ("Model:Support.Client", "Model:Support.Base"),
        ("Model:Support.Client", "Model:Support.Flag"),
    }
    assert {
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    } == {
        ("Model:Abstract." + suffix, "Index:Impl." + suffix)
        for suffix in ["Build", "Record", "Record.<constructor>"]
    }
    assert {
        e.target_id
        for e in graph.edges
        if e.source_id == "Index:Impl.Build" and e.kind == EdgeKind.REFERENCES
    } == {
        "Model:Support.Client",
        "Model:Support.Client.<constructor>",
        "Model:Support.History",
        "Model:Support.History.<constructor>",
    }
    assert any(
        e.source_id == "Index:Impl"
        and e.target_id == "Model:Abstract"
        and dict(e.attributes).get("reference_context") == "refinement"
        for e in graph.edges
    )
    assert set(graph.annotations) == {"Model:Abstract.Build", "Model:Abstract.Record.<constructor>"}


def test_same_name_module_is_not_a_constructor_and_duplicate_members_stay_ambiguous(
    tmp_path: Path,
) -> None:
    path = tmp_path / "Modules.dfy"
    path.write_text(
        "module Widget { class Widget { constructor() {} } }\n"
        "module U { import opened Widget\n"
        "  class Twice { constructor() {} constructor() {} }\n"
        "  class Plain {}\n"
        "  method M() { var w := new Widget(); var p := new Plain; var t := new Twice(); }\n"
        "}\n"
    )
    graph = parse_file(str(path), "dafny", strict=True)
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        "Modules:Widget.Widget.<constructor>"
    ]
    assert not any(
        e.kind == EdgeKind.REFERENCES and e.target_id == "Modules:Widget" for e in graph.edges
    )


def test_opened_import_collisions_reject_binding_and_incompatible_refinements(
    tmp_path: Path,
) -> None:
    path = tmp_path / "Conflict.dfy"
    path.write_text(
        "module A { class X { constructor(){} } }\n"
        "module B { class X { constructor(){} } }\n"
        "abstract module Base { import opened A method Run(x:int) function F():int }\n"
        "module Derived refines Base { import opened B\n"
        "  method Run() { var c := new X(); } method F() {} }\n"
    )
    graph = parse_file(str(path), "dafny", strict=True)
    assert not any(e.kind in {EdgeKind.CALLS, EdgeKind.CORRESPONDS_TO} for e in graph.edges)
