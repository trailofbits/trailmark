"""Julia type heads, direct supertypes and ownership through a base edit."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(tmp_path: Path, source: str) -> CodeGraph:
    path = tmp_path / "app.jl"
    path.write_text(source)
    return parse_file(str(path), strict=True)


def _edges(graph: CodeGraph, kind: EdgeKind) -> set[tuple[str, str]]:
    return {(e.source_id, e.target_id) for e in graph.edges if e.kind == kind}


def test_reparenting_does_not_rename_members_or_steal_calls(tmp_path: Path) -> None:
    template = """abstract type Alpha end
abstract type Bravo end
normalize(x) = x
struct Route <: BASE
    value::Int
    Route(x) = new(normalize(x))
end
(r::Route)(x) = normalize(x)
struct Steady <: Alpha end
"""
    runs = []
    for base in ("Alpha", "Bravo"):
        graph = _parse(tmp_path, template.replace("BASE", base))
        runs.append(QueryEngine.from_graph(graph))
        assert graph.nodes["app:Route"].name == "Route"
        assert graph.nodes["app:Route"].kind == NodeKind.STRUCT
        assert _edges(graph, EdgeKind.INHERITS) == {
            ("app:Route", f"app:{base}"),
            ("app:Steady", "app:Alpha"),
        }
        assert {edge for edge in _edges(graph, EdgeKind.CONTAINS) if edge[0] == "app:Route"} == {
            ("app:Route", "app:Route.Route"),
            ("app:Route", "app:Route.__call__"),
        }
        assert {src for src, dst in _edges(graph, EdgeKind.CALLS) if dst == "app:normalize"} == {
            "app:Route.Route",
            "app:Route.__call__",
        }
        [edge] = [
            e for e in graph.edges if e.kind == EdgeKind.INHERITS and e.source_id == "app:Route"
        ]
        assert edge.confidence == EdgeConfidence.INFERRED
        assert edge.location and edge.location.start_line == edge.location.end_line == 4
        assert (edge.location.start_col, edge.location.end_col) == (16, 21)
    diff = runs[1].diff_against(runs[0])
    assert not diff["nodes"]["added"] and not diff["nodes"]["removed"]
    for side, base in [("removed", "Alpha"), ("added", "Bravo")]:
        [edge] = diff["edges"][side]
        assert (edge["kind"], edge["source"], edge["target"]) == (
            "inherits",
            "app:Route",
            f"app:{base}",
        )


def test_parametric_abstract_mutable_and_primitive_headers(tmp_path: Path) -> None:
    source = """module Model
    abstract type Root end
    abstract type Family{T} <: Root end
    mutable struct Route{T<:Integer} <: Family{T}
        n::T
        Route(n::T) where T = new{T}(n)
    end
    (r::Route{T})(x) where T = x
    primitive type Flag <: Family{Bool} 8 end
    struct Limited{T<:Root} end
end
"""
    graph = _parse(tmp_path, source)
    assert graph.nodes["app:Model.Family"].kind == NodeKind.INTERFACE
    assert graph.nodes["app:Model.Flag"].kind == NodeKind.STRUCT
    assert "app:Model.Limited" in graph.nodes
    assert _edges(graph, EdgeKind.INHERITS) == {
        ("app:Model.Family", "app:Model.Root"),
        ("app:Model.Route", "app:Model.Family"),
        ("app:Model.Flag", "app:Model.Family"),
    }
    assert {dst for src, dst in _edges(graph, EdgeKind.CONTAINS) if src == "app:Model.Route"} == {
        "app:Model.Route.Route",
        "app:Model.Route{T}.__call__",
    }
    locations = set()
    for edge in graph.edges:
        if edge.kind == EdgeKind.INHERITS:
            site = edge.location
            assert site and site.start_line == site.end_line
            text = source.splitlines()[site.start_line - 1]
            locations.add((site.start_line, text[site.start_col : site.end_col]))
    assert locations == {(3, "Root"), (4, "Family{T}"), (9, "Family{Bool}")}


def test_qualification_respects_module_boundaries(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """abstract type Alpha end
module Model
    abstract type Alpha end
    struct Local <: Alpha end
    struct Qualified <: Model.Alpha end
    module Child
        abstract type BaseType{T} end
    end
end
module Alternate
    struct NoImplicitParent <: Alpha end
    struct NoImplicitSibling <: Model.Alpha end
    struct Explicit <: Main.Alpha end
end
struct Bare <: Alpha end
struct Remote <: Model.Alpha end
struct Generic{T} <: Model.Child.BaseType{T} end
""",
    )
    assert _edges(graph, EdgeKind.INHERITS) == {
        ("app:Model.Local", "app:Model.Alpha"),
        ("app:Model.Qualified", "app:Model.Alpha"),
        ("app:Alternate.Explicit", "app:Alpha"),
        ("app:Bare", "app:Alpha"),
        ("app:Remote", "app:Model.Alpha"),
        ("app:Generic", "app:Model.Child.BaseType"),
    }


@pytest.mark.parametrize(
    "source",
    [
        "struct Route <: Alpha end\nabstract type Alpha end",
        "abstract type Alpha end\nabstract type Alpha end\nstruct Route <: Alpha end",
        "if flag\n abstract type Alpha end\nend\nstruct Route <: Alpha end",
        "struct Alpha end\nstruct Route <: Alpha end",
        "abstract type Alpha end\nstruct Route <: Missing.Alpha end",
        "abstract type Alpha end\nstruct Route <: choose(Alpha) end",
        "abstract type Alpha end\nstruct Route{Alpha} <: Alpha end",
        "abstract type Alpha{T} end\nstruct Route <: Alpha end",
        "abstract type Alpha end\nstruct Route <: Alpha{Int} end",
        "abstract type Alpha{T} end\nstruct Route <: Alpha{Int,Bool} end",
        "abstract type Alpha end\nstruct Route{T<:Alpha} end",
        "module A\n abstract type Alpha end\nend\nstruct Route{A} <: A.Alpha end",
        "abstract type Alpha end\nconst Alias = Alpha\nstruct Route <: Alias end",
        "abstract type Alpha end\nstruct Route <: Alpha end\nimport Other: Alpha",
        'abstract type Alpha end\ninclude("other.jl")\nstruct Route <: Alpha end',
    ],
)
def test_unproven_supertypes_preserve_the_declared_name(tmp_path: Path, source: str) -> None:
    graph = _parse(tmp_path, source + "\n")
    assert graph.nodes["app:Route"].name == "Route"
    assert not _edges(graph, EdgeKind.INHERITS)


@pytest.mark.parametrize("receiver", ["Route{T}", "Unknown{T}", "Route{T,T}"])
def test_generic_receiver_requires_a_matching_local_head(tmp_path: Path, receiver: str) -> None:
    graph = _parse(
        tmp_path,
        f"struct Route{{T}} end\n(r::{receiver})(x) where T = x\n",
    )
    method = f"app:{receiver}.__call__"
    assert dict(graph.nodes[method].attributes)["julia_receiver_type"] == receiver
    owners = {src for src, dst in _edges(graph, EdgeKind.CONTAINS) if dst == method}
    assert owners == ({"app:Route"} if receiver == "Route{T}" else {"app"})


def test_no_basename_fallback_across_files_or_languages(tmp_path: Path) -> None:
    (tmp_path / "app.jl").write_text("struct Route <: Alpha end\n")
    (tmp_path / "library.jl").write_text("abstract type Alpha end\n")
    (tmp_path / "foreign.py").write_text("class Alpha: pass\n")
    graph = parse_directory(str(tmp_path), language="auto", strict=True)
    assert {"app:Route", "library:Alpha", "foreign:Alpha"} <= graph.nodes.keys()
    assert not _edges(graph, EdgeKind.INHERITS)
