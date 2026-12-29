"""Circom 2.2 bus declarations, signal roles and include visibility."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_NESTED = """\
pragma circom 2.2.0;
function width() { return 2; }
/// A parameterized bus.
bus Item(n) { signal data[n]; }
bus Group() { Item(width()) member; }
template Route() {
    input Group() arg;
    signal output x;
    x <== arg.member.data[0];
}
component main = Route();
"""

_TYPES = "bus Alpha() { signal n; }\nbus Bravo() { signal n; }\n"
_ROUTE = "template Route() { input Alpha() arg; signal output x; x <== arg.n; }\n"
_MAIN = "component main = Route();\n"


def _dependencies(graph: CodeGraph, kind: EdgeKind) -> list[tuple[str, str]]:
    return [(e.source_id, e.target_id) for e in graph.edges if e.kind == kind]


def test_nested_bus_keeps_real_argument_call(tmp_path: Path) -> None:
    path = tmp_path / "pair.circom"
    path.write_text(_NESTED)
    graph = parse_file(str(path), strict=True)
    item = graph.nodes["pair:Item"]
    assert item.kind == NodeKind.STRUCT
    assert dict(item.attributes)["circom_bus"] is True
    assert item.docstring == "A parameterized bus."
    assert [p.name for p in item.parameters] == ["n"]
    assert graph.nodes["pair:Route"].parameters == ()
    assert _dependencies(graph, EdgeKind.CALLS) == [
        ("pair:Group", "pair:width"),
        ("pair:main", "pair:Route"),
    ]
    assert sorted((s.caller_id, s.syntax) for s in graph.call_sites.values()) == [
        ("pair:Group", "width()"),
        ("pair:main", "Route()"),
    ]
    assert _dependencies(graph, EdgeKind.TYPE_USES) == [
        ("pair:Group", "pair:Item"),
        ("pair:Route", "pair:Group"),
    ]
    edge = next(e for e in graph.edges if e.kind == EdgeKind.TYPE_USES)
    assert dict(edge.attributes) == {
        "circom_bus_role": "intermediate",
        "circom_bus_fields": "member",
        "type_name": "Item",
    }
    assert edge.location and edge.location.start_line == 5
    assert (
        _NESTED.splitlines()[4][edge.location.start_col : edge.location.end_col] == "Item(width())"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="circom")
    assert [r["node_id"] for r in engine.attack_surface()] == ["pair:main"]
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.to_json() == engine.to_json()


@pytest.mark.parametrize(
    "header",
    ["input Alpha()", "Alpha() input", "input Alpha", "Alpha input", "input Alpha() {flag}"],
)
def test_bus_role_and_multiple_array_fields(tmp_path: Path, header: str) -> None:
    path = tmp_path / "pair.circom"
    path.write_text(
        "pragma circom 2.2.0;\n"
        + _TYPES
        + f"template Route() {{ {header} a[2], b; output signal x; x <== a[0].n + b.n; }}\n"
        + _MAIN
    )
    graph = parse_file(str(path), strict=True)
    assert _dependencies(graph, EdgeKind.CALLS) == [("pair:main", "pair:Route")]
    assert _dependencies(graph, EdgeKind.TYPE_USES) == [("pair:Route", "pair:Alpha")]
    edge = next(e for e in graph.edges if e.kind == EdgeKind.TYPE_USES)
    assert dict(edge.attributes)["circom_bus_role"] == "input"
    assert dict(edge.attributes)["circom_bus_fields"] == "a,b"
    assert edge.confidence == EdgeConfidence.CERTAIN


@pytest.mark.parametrize("moved", [False, True])
def test_bus_change_affects_one_template(tmp_path: Path, moved: bool) -> None:
    preamble = "pragma circom 2.2.0;\n"
    if moved:
        (tmp_path / "types.circom").write_text(preamble + _TYPES)
        (tmp_path / "lib.circom").write_text(preamble + 'include "types.circom";\n')
    (tmp_path / "decoy.circom").write_text(preamble + _TYPES)
    (tmp_path / "names.py").write_text("class Alpha: pass\nclass Bravo: pass\n")
    program = tmp_path / "pair.circom"
    prefix = "types" if moved else "pair"
    queries = []
    for name in ("Alpha", "Bravo"):
        program.write_text(
            preamble
            + ('include "lib.circom";\n' if moved else _TYPES)
            + _ROUTE.replace("Alpha", name)
            + _ROUTE.replace("Route", "Steady")
            + _MAIN
        )
        graph = parse_directory(str(tmp_path), "circom,python", strict=True)
        assert _dependencies(graph, EdgeKind.CALLS) == [("pair:main", "pair:Route")]
        assert _dependencies(graph, EdgeKind.TYPE_USES) == [
            ("pair:Route", f"{prefix}:{name}"),
            ("pair:Steady", f"{prefix}:Alpha"),
        ]
        expected = EdgeConfidence.INFERRED if moved else EdgeConfidence.CERTAIN
        assert all(e.confidence == expected for e in graph.edges if e.kind == EdgeKind.TYPE_USES)
        queries.append(QueryEngine.from_graph(graph))
    diff = queries[1].diff_against(queries[0])
    for section, name in [("added", "Bravo"), ("removed", "Alpha")]:
        assert [(e["source"], e["target"]) for e in diff["edges"][section]] == [
            ("pair:Route", f"{prefix}:{name}")
        ]


@pytest.mark.parametrize(
    "declarations",
    [
        "",
        "template Alpha() {}",
        "function Alpha() {return 2;}",
        "bus Alpha() { signal x; } bus Alpha() {signal y;}",
        'include "types.circom"; include "decoy.circom";',
    ],
)
def test_unknown_or_ambiguous_bus_has_no_target(tmp_path: Path, declarations: str) -> None:
    preamble = "pragma circom 2.2.0;\n"
    for name in ["types", "decoy"]:
        (tmp_path / f"{name}.circom").write_text(preamble + _TYPES)
    (tmp_path / "pair.circom").write_text(preamble + declarations + "\n" + _ROUTE + _MAIN)
    graph = parse_directory(str(tmp_path), "circom", strict=True)
    assert _dependencies(graph, EdgeKind.TYPE_USES) == []
    assert _dependencies(graph, EdgeKind.CALLS) == [("pair:main", "pair:Route")]


def test_malformed_bus_keeps_diagnostic(tmp_path: Path) -> None:
    path = tmp_path / "pair.circom"
    path.write_text("pragma circom 2.2.0;\nbus Point( { signal n; }\n")
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert all(d.location.start_line == 2 and d.message for d in graph.parse_diagnostics)
    with pytest.raises(ValueError, match="diagnostic"):
        parse_file(str(path), strict=True)
