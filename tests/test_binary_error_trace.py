"""Binary failure evidence uses observed callsites and exact runtime names."""

import json
from pathlib import Path

import pytest

from trailmark.models import (
    CodeEdge,
    CodeGraph,
    CodeUnit,
    EdgeConfidence,
    EdgeKind,
    NodeKind,
    NodeOrigin,
    SourceLocation,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_imported_failure_sites_and_binary_callers(tmp_path: Path) -> None:
    binary = {
        "artifact": {"key": "app", "path": "app.bin"},
        "functions": [{"name": "main"}, {"name": "fail"}],
        "calls": [
            {"source": "main", "target": "fail", "callsite": "0x40"},
            {"source": "main", "target": "fail", "callsite": 8},
            {"source": "fail", "target": "abort", "address": "0x70"},
            {"source": "fail", "target": "__cxa_throw", "callsite": 96},
            {"source": "fail", "target": "abort_handler", "callsite": 80},
            {"source": "fail", "target": "abort", "kind": "indirect"},
        ],
    }
    path = tmp_path / "binary.json"
    path.write_text(json.dumps(binary))
    graph = CodeGraph()
    engine = QueryEngine.from_graph(graph)
    engine.augment_binary(str(path))
    trace = engine.error_trace("bin.app:fail")
    assert trace["gaps"] == ["binary_unwind_unknown"]
    assert not trace["truncated"] and trace["candidates"] == []
    assert [(s["action"], s["expression"], s["address"]) for s in trace["origins"]] == [
        ("throw", "__cxa_throw", 96),
        ("terminate", "abort", 112),
    ]
    assert all(s["confidence"] == "uncertain" for s in trace["origins"])
    assert [(p["origin"], p["outcome"], p["steps"][1]["address"]) for p in trace["paths"]] == [
        (0, "graph_boundary", 8),
        (0, "graph_boundary", 64),
        (1, "terminated", 8),
        (1, "terminated", 64),
    ]
    partial = engine.error_trace("bin.app:fail", max_paths=2)
    assert partial["truncated"] and "path_limit" in partial["gaps"]
    assert partial["paths"] == trace["paths"][:2]
    assert not engine.error_trace("bin.app:fail", max_paths=4)["truncated"]
    shallow = engine.error_trace("bin.app:fail", max_depth=0)
    assert shallow["truncated"] and "depth_limit" in shallow["gaps"]
    assert [p["outcome"] for p in shallow["paths"]] == ["depth_limit", "depth_limit"]
    assert engine.error_trace("bin.app:main")["origins"] == []


def test_native_import_stub_and_recursion_skip_source_and_linkage_edges() -> None:
    loc = SourceLocation("image", 0, 0)
    func = CodeUnit("bin.app:f", "f", NodeKind.FUNCTION, loc, origin=NodeOrigin.BINARY)
    stub = CodeUnit(
        "bin.app:stub",
        "stub",
        NodeKind.FUNCTION,
        loc,
        origin=NodeOrigin.BINARY,
        attributes=(("import_symbol", "___cxa_rethrow"),),
    )
    source = CodeUnit("app:f", "f", NodeKind.FUNCTION, SourceLocation("app.cpp", 1, 1))
    graph = CodeGraph(
        nodes={n.id: n for n in (func, stub, source)},
        edges=[
            CodeEdge(
                func.id, stub.id, EdgeKind.CALLS, attributes=(("callsite", "bad"), ("address", -1))
            ),
            CodeEdge(func.id, stub.id, EdgeKind.CALLS, attributes=(("kind", "linkage"),)),
            CodeEdge(func.id, stub.id, EdgeKind.CORRESPONDS_TO),
            CodeEdge(source.id, func.id, EdgeKind.CALLS),
            CodeEdge(func.id, func.id, EdgeKind.CALLS, attributes=(("callsite", 0),)),
        ],
    )
    result = graph.error_trace(func.id)
    assert result and result.truncated
    assert result.gaps == ("binary_unwind_unknown", "cycle")
    (origin,) = result.origins
    assert origin.address is None and origin.confidence == EdgeConfidence.UNCERTAIN
    assert origin.action == "rethrow"
    (path,) = result.paths
    assert path.outcome == "cycle"
    assert [(step.node_id, step.address) for step in path.steps] == [(func.id, None), (func.id, 0)]
