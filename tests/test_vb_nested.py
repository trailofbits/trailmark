"""VB.NET nested declarations retain ownership and lexical type links."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind, NodeOrigin, TypeRef
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(tmp_path: Path, source: str) -> CodeGraph:
    path = tmp_path / "pair.vb"
    path.write_text(source)
    return parse_file(str(path), strict=True)


def _uses(graph: CodeGraph) -> list[tuple[str, str]]:
    edges = [e for e in graph.edges if e.kind == EdgeKind.TYPE_USES]
    assert all(e.confidence == EdgeConfidence.CERTAIN for e in edges)
    return sorted((e.source_id, e.target_id) for e in edges)


def _route(name: str) -> str:
    return f"Function Route(n As {name}) As {name}\n Return n\nEnd Function\n"


def test_replacing_one_nested_signature_changes_only_its_edges(tmp_path: Path) -> None:
    def build(typ: str) -> QueryEngine:
        graph = _parse(
            tmp_path,
            "Module Pair\nClass Alpha\nEnd Class\nClass Bravo\nEnd Class\n"
            + _route(typ)
            + _route("Alpha").replace("Route", "Steady")
            + "End Module\n",
        )
        for name, line in [("Alpha", 2), ("Bravo", 4)]:
            unit = graph.nodes[f"pair:Pair.{name}"]
            assert unit.name == name
            assert unit.kind == NodeKind.CLASS
            assert unit.origin == NodeOrigin.SOURCE
            assert (unit.location.start_line, unit.location.start_col) == (line, 0)
            assert [
                e.source_id
                for e in graph.edges
                if e.kind == EdgeKind.CONTAINS and e.target_id == unit.id
            ] == ["pair:Pair"]
        assert _uses(graph) == [
            ("pair:Pair.Route", f"pair:Pair.{typ}"),
            ("pair:Pair.Steady", "pair:Pair.Alpha"),
        ]
        engine = QueryEngine.from_graph(graph)
        assert [ref["name"] for ref in engine.type_references("pair:Pair.Route")] == [typ, typ]
        return engine

    before = build("Alpha")
    after = build("Bravo")
    delta = after.diff_against(before)
    assert [unit["id"] for unit in delta["nodes"]["modified"]] == ["pair:Pair.Route"]
    for key, typ in [("added", "Bravo"), ("removed", "Alpha")]:
        assert [(e["source"], e["target"]) for e in delta["edges"][key]] == [
            ("pair:Pair.Route", f"pair:Pair.{typ}")
        ]
    restored = QueryEngine.from_snapshot(after.to_snapshot(), verify_sources=True)
    assert not any(restored.diff_against(after)["edges"].values())


@pytest.mark.parametrize(
    ("outer", "inner", "body", "kind"),
    [
        ("Class", "Interface", "", NodeKind.INTERFACE),
        ("Module", "Enum", " Value\n", NodeKind.ENUM),
        ("Interface", "Structure", " Dim n As Integer\n", NodeKind.STRUCT),
        ("Structure", "Class", "", NodeKind.CLASS),
    ],
)
def test_each_non_module_block_can_be_a_member(
    tmp_path: Path, outer: str, inner: str, body: str, kind: NodeKind
) -> None:
    host = "Dim n As Integer\n" if outer == "Structure" else ""
    method = _route("aLpHa") if outer != "Interface" else "Function Route(n As aLpHa) As aLpHa\n"
    graph = _parse(
        tmp_path,
        f"Namespace N\n{outer} Pair\n{host}{method}"
        f"Public {inner} Alpha\n{body}End {inner}\nEnd {outer}\nEnd Namespace\n",
    )
    assert graph.nodes["pair:N.Pair.Alpha"].kind == kind
    assert graph.nodes["pair:N.Pair.Route"].return_type == TypeRef("aLpHa")
    assert _uses(graph) == [("pair:N.Pair.Route", "pair:N.Pair.Alpha")]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("access", ["Public", "Private"])
def test_qualified_construction_and_shared_calls_obey_access(
    tmp_path: Path, access: str, newline: str
) -> None:
    source = (
        "Class Outer\n"
        f" {access} Class Alpha\n"
        "  Public Sub New(x As Integer)\n"
        "   Inspect()\n"
        "  End Sub\n"
        "  Public Shared Sub Inspect()\n"
        "  End Sub\n"
        "  Public Sub Main()\n"
        "  End Sub\n"
        " End Class\n"
        "End Class\n"
        "Module App\n"
        " Sub Main()\n"
        "  Dim n = New Outer.Alpha(42)\n"
        "  Outer.Alpha.Inspect()\n"
        " End Sub\n"
        "End Module\n"
    )
    graph = _parse(tmp_path, source.replace("\n", newline))
    assert list(detect_entrypoints(graph, str(tmp_path))) == ["pair:App.Main"]
    query = QueryEngine.from_graph(graph)
    [inner] = query.call_sites("pair:Outer.Alpha.New")
    assert inner["bindings"] == [
        {"target_id": "pair:Outer.Alpha.Inspect", "confidence": "inferred"}
    ]
    constructor, shared = query.call_sites("pair:App.Main")
    assert constructor["syntax"] == "New Outer.Alpha(42)"
    assert constructor["location"]["start_line"] == 14
    assert constructor["arguments"][0]["expression"] == "42"
    assert shared["syntax"] == "Outer.Alpha.Inspect()"
    assert shared["location"]["start_line"] == 15
    for site, member in [(constructor, "New"), (shared, "Inspect")]:
        [binding] = site["bindings"]
        if access == "Public":
            assert binding == {"target_id": f"pair:Outer.Alpha.{member}", "confidence": "inferred"}
        else:
            assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY
            assert binding["confidence"] == "uncertain"


@pytest.mark.parametrize("language", ["vb", "auto"])
def test_moving_a_type_between_module_and_class_changes_visibility(
    tmp_path: Path, language: str
) -> None:
    types = tmp_path / "types.vb"
    (tmp_path / "use.vb").write_text(
        "Class Caller\n"
        + _route("Alpha")
        + _route("Pair.Alpha").replace("Route", "Steady")
        + "End Class\n"
    )
    (tmp_path / "other.py").write_text("class Alpha: pass\n")
    for owner, access, expected in [
        ("Module", "Public", ["Route", "Steady"]),
        ("Class", "Public", ["Steady"]),
        ("Module", "Private", []),
        ("Class", "Private", []),
    ]:
        types.write_text(f"{owner} Pair\n{access} Class Alpha\nEnd Class\nEnd {owner}\n")
        graph = parse_directory(str(tmp_path), language=language, strict=True)
        assert _uses(graph) == [(f"use:Caller.{name}", "types:Pair.Alpha") for name in expected]


@pytest.mark.parametrize(
    ("typ", "target"),
    [
        ("Alpha", "pair:Pair.Alpha"),
        ("Global.Alpha", "pair:Alpha"),
        ("pAiR.aLPHa", "pair:Pair.Alpha"),
        ("[Integer]", "pair:Pair.Integer"),
        ("Integer", None),
    ],
)
def test_names_are_resolved_inside_out(tmp_path: Path, typ: str, target: str | None) -> None:
    graph = _parse(
        tmp_path,
        "Class Alpha\nEnd Class\nClass Pair\n"
        "<System.Serializable>\nClass Alpha\nEnd Class\n"
        "Class [Integer]\nEnd Class\n"
        "Class Inner\n" + _route(typ) + "End Class\nEnd Class\n",
    )
    assert _uses(graph) == ([("pair:Pair.Inner.Route", target)] if target else [])


@pytest.mark.parametrize(
    "source",
    [
        "Class Pair\nClass Alpha\nEnd Class\nClass ALPHA\nEnd Class\n"
        + _route("Alpha")
        + "End Class\n",
        "Class Pair\nClass Alpha\nEnd Class\nClass Inner(Of Alpha)\n"
        + _route("Alpha")
        + "End Class\nEnd Class\n",
        "Class Pair\nClass Alpha(Of T)\nEnd Class\n" + _route("Alpha") + "End Class\n",
        "Module A\nClass Alpha\nEnd Class\nEnd Module\n"
        "Module B\nClass Alpha\nEnd Class\nEnd Module\nClass Pair\n"
        + _route("Alpha")
        + "End Class\n",
        "Class Pair\nPrivate Class Holder\nPublic Class Alpha\n"
        "End Class\nEnd Class\nEnd Class\nClass Other\n"
        + _route("Pair.Holder.Alpha")
        + "End Class\n",
    ],
)
def test_a_name_alone_cannot_select_a_nested_type(tmp_path: Path, source: str) -> None:
    assert not _uses(_parse(tmp_path, source))


@pytest.mark.parametrize(
    ("clause", "kind", "relation"),
    [("Inherits", "Class", EdgeKind.INHERITS), ("Implements", "Interface", EdgeKind.IMPLEMENTS)],
)
def test_nested_heritage_has_a_located_sibling_target(
    tmp_path: Path, clause: str, kind: str, relation: EdgeKind
) -> None:
    graph = _parse(
        tmp_path,
        f"Class Outer\n{kind} Alpha\nEnd {kind}\n"
        f"Class Route\n {clause} aLpHa\nEnd Class\nEnd Class\n",
    )
    [edge] = [e for e in graph.edges if e.kind == relation]
    assert (edge.source_id, edge.target_id) == ("pair:Outer.Route", "pair:Outer.Alpha")
    assert edge.location is not None and edge.location.start_line == 5
    assert edge.confidence == EdgeConfidence.INFERRED


def test_nested_modules_still_report_syntax_errors(tmp_path: Path) -> None:
    path = tmp_path / "pair.vb"
    path.write_text("Class Outer\nModule Inner\nEnd Module\nEnd Class\n")
    assert parse_file(str(path)).parse_diagnostics
    with pytest.raises(ValueError):
        parse_file(str(path), strict=True)
