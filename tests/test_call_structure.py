"""Resolved source calls have different function and module projections."""

from __future__ import annotations

from pathlib import Path

import pytest

from trailmark.models import (
    CallGroup,
    CodeEdge,
    CodeGraph,
    CodeUnit,
    EdgeConfidence,
    EdgeKind,
    NodeKind,
    NodeOrigin,
    SourceLocation,
)
from trailmark.query import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def _unit(
    key: str,
    complexity: int | None = None,
    *,
    kind: NodeKind = NodeKind.FUNCTION,
    origin: NodeOrigin = NodeOrigin.SOURCE,
    file: str = "src.py",
) -> CodeUnit:
    return CodeUnit(
        key, key, kind, SourceLocation(file, 1, 2), origin=origin, cyclomatic_complexity=complexity
    )


def _call(
    source: str, target: str, confidence: EdgeConfidence = EdgeConfidence.CERTAIN
) -> CodeEdge:
    return CodeEdge(source, target, EdgeKind.CALLS, confidence)


def test_metrics_count_distinct_resolved_source_neighbors() -> None:
    nodes = [
        _unit("m:self", 1),
        _unit("m:C.run", 7, kind=NodeKind.METHOD),
        _unit("m:idle", 0),
        _unit("m:absent"),
        _unit("m:other", 7),
        _unit("m:C", 90, kind=NodeKind.CLASS),
        _unit("proxy", kind=NodeKind.PROXY, origin=NodeOrigin.PROXY),
        _unit("native", origin=NodeOrigin.BINARY),
        _unit("shim", origin=NodeOrigin.SYNTHETIC),
    ]
    edges = [
        _call("m:self", "m:self"),
        _call("m:self", "m:self", EdgeConfidence.INFERRED),
        _call("m:C.run", "m:self", EdgeConfidence.INFERRED),
        _call("m:C.run", "m:self", EdgeConfidence.UNCERTAIN),
        _call("m:self", "m:C.run", EdgeConfidence.UNCERTAIN),
        _call("m:other", "m:self"),
        _call("m:other", "m:self"),
        CodeEdge("m:self", "m:other", EdgeKind.REFERENCES),
        CodeEdge("m:self", "m:C.run", EdgeKind.CONTAINS),
    ]
    for endpoint in ("m:C", "proxy", "native", "shim", "missing"):
        edges.extend([_call("m:self", endpoint), _call(endpoint, "m:self")])

    graph = CodeGraph(nodes={unit.id: unit for unit in nodes}, edges=edges)
    report = graph.call_structure()
    assert report.resolved_call_pairs == 3
    assert not report.recursive_groups and not report.module_cycles
    assert [
        (m.node_id, m.cyclomatic_complexity, m.caller_count, m.callee_count, m.self_recursive)
        for m in report.functions
    ] == [
        ("m:C.run", 7, 0, 1, False),
        ("m:other", 7, 0, 1, False),
        ("m:self", 1, 2, 0, True),
        ("m:idle", 0, 0, 0, False),
        ("m:absent", None, 0, 0, False),
    ]
    assert (
        graph.call_structure()
        == CodeGraph(
            nodes={unit.id: unit for unit in reversed(nodes)}, edges=list(reversed(edges))
        ).call_structure()
    )


def test_module_cycle_can_exist_without_recursive_functions() -> None:
    left, right = r"lib::pkg\.c", r"app::pkg\.c"
    a, b, c, d = f"{left}:a", f"{right}:T::b", f"{left}:c", f"{left}:d"
    nodes = (a, b, c, d, "other:one", "bare", f"{left}:sink")
    graph = CodeGraph(
        nodes={key: _unit(key) for key in nodes},
        edges=[
            _call(a, b),
            _call(c, b),
            _call(b, d),
            _call(a, c),  # Same module.
            _call(d, "other:one"),  # Leaves the group.
            _call("other:one", "bare"),
            _call("bare", f"{left}:sink"),
        ],
    )
    report = graph.call_structure()
    assert report.resolved_call_pairs == 7
    assert report.module_cycles == (CallGroup((right, left), ((b, d), (a, b), (c, b))),)
    owners = {m.node_id: m.module_id for m in report.functions}
    assert owners[b] == right and owners[a] == left
    assert owners["bare"] is None
    assert report.recursive_groups == ()


def test_maximal_groups_are_stable_and_exclude_self_calls_and_bridges() -> None:
    ids = ("a:f", "a:g", "b:f", "c:h", "d:j", "d:k", "d:l")
    pairs = [
        ("a:f", "a:g"),
        ("a:g", "a:f"),
        ("a:g", "b:f"),
        ("b:f", "c:h"),
        ("c:h", "b:f"),
        ("c:h", "d:j"),
        ("d:j", "d:k"),
        ("d:k", "d:l"),
        ("d:l", "d:j"),
        ("d:l", "d:k"),
        ("d:l", "d:l"),
    ]
    graph = CodeGraph(
        nodes={key: _unit(key) for key in ids},
        edges=[_call(*pair) for pair in reversed(pairs)],
    )
    report = graph.call_structure()
    assert report.recursive_groups == (
        CallGroup(ids[4:], tuple(pairs[6:10])),
        CallGroup(ids[:2], tuple(pairs[:2])),
        CallGroup(ids[2:4], tuple(pairs[3:5])),
    )
    assert report.module_cycles == (CallGroup(("b", "c"), tuple(pairs[3:5])),)
    assert [m.node_id for m in report.functions if m.self_recursive] == ["d:l"]


def test_module_identity_follows_the_defining_file() -> None:
    nodes = [
        _unit("pkg", kind=NodeKind.MODULE, file="other.py"),
        _unit("pkg:part", kind=NodeKind.MODULE, file="pkg:part.py"),
        _unit("pkg:part:C.run", kind=NodeKind.METHOD, file="pkg:part.py"),
        _unit("pkg:C", kind=NodeKind.CLASS, file="other.py"),
        _unit("pkg:work", file="other.py"),
    ]
    graph = CodeGraph(
        nodes={unit.id: unit for unit in nodes},
        edges=[
            CodeEdge("pkg:C", "pkg:part:C.run", EdgeKind.CONTAINS),
            _call("pkg:work", "pkg:part:C.run"),
            _call("pkg:part:C.run", "pkg:work"),
        ],
    )
    assert graph.call_structure().module_cycles[0].members == ("pkg", "pkg:part")


@pytest.mark.parametrize(
    ("kind", "origin"),
    [(NodeKind.CLASS, NodeOrigin.SOURCE), (NodeKind.MODULE, NodeOrigin.SYNTHETIC)],
)
def test_only_source_modules_can_own_a_qualified_function(
    kind: NodeKind, origin: NodeOrigin
) -> None:
    # A shorter prefix in the same file can name a class or a synthetic module.
    nodes = [
        _unit("pkg", kind=kind, origin=origin),
        _unit("pkg:part", kind=NodeKind.MODULE),
        _unit("pkg:part:run"),
    ]
    graph = CodeGraph(nodes={unit.id: unit for unit in nodes})
    (function,) = graph.call_structure().functions
    assert function.module_id == "pkg:part"


def test_same_module_names_in_distinct_source_roots_remain_separate(tmp_path: Path) -> None:
    roots = []
    for name in ("left", "right"):
        folder = tmp_path / name
        folder.mkdir()
        roots.append(SourceRoot(str(folder), name))
        (folder / "writer.py").write_text(
            "from reader import read\ndef run(): return read()\ndef done(): pass\n"
        )
        (folder / "reader.py").write_text("from writer import done\ndef read(): return done()\n")
    engine = QueryEngine.from_directory(str(tmp_path), source_policy=SourcePolicy(tuple(roots)))
    assert engine.recursive_groups() == []
    assert engine.module_cycles() == [
        {
            "members": [f"{root}::reader", f"{root}::writer"],
            "calls": [
                {"source": f"{root}::reader:read", "target": f"{root}::writer:done"},
                {"source": f"{root}::writer:run", "target": f"{root}::reader:read"},
            ],
        }
        for root in ("left", "right")
    ]
