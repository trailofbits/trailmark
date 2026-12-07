"""Snapshot vectors for real binary evidence and generated proxy locations."""

import json
from dataclasses import replace
from typing import Any

import pytest

from tests.test_binary_models import evidence
from trailmark.models import (
    CodeEdge,
    CodeGraph,
    CodeUnit,
    EdgeKind,
    NodeKind,
    NodeOrigin,
    SourceLocation,
)
from trailmark.query.api import QueryEngine
from trailmark.storage.graph_store import GraphStore


@pytest.mark.mutation_fast
@pytest.mark.parametrize("entrypoint", ["snapshot", "import"])
@pytest.mark.parametrize("start", [-1, 0])
def test_binary_addresses_cannot_be_negative_even_with_a_matching_image_base(
    entrypoint: str, start: int
) -> None:
    graph = evidence()
    graph.binary_artifacts["image"] = replace(graph.binary_artifacts["image"], image_base=start)
    graph.binary_ranges["range"] = replace(
        graph.binary_ranges["range"], start=start, end=1, rva=0, file_offset=0
    )
    graph.binary_source_mappings.clear()

    def restore() -> None:
        if entrypoint == "snapshot":
            QueryEngine.from_snapshot(json.dumps(graph.to_snapshot()))
        else:
            GraphStore(CodeGraph()).add_binary_graph(graph)

    if start < 0:
        with pytest.raises(ValueError, match="Invalid binary range"):
            restore()
    else:
        restore()


@pytest.mark.mutation_fast
@pytest.mark.parametrize("entrypoint", ["snapshot", "import"])
@pytest.mark.parametrize(
    "collection,key,changes",
    [
        ("binary_artifacts", "image", {"sha256": "a" * 63}),
        ("binary_artifacts", "image", {"sha256": "g" * 64}),
        ("binary_ranges", "range", {"node_id": "a:helper"}),
        ("nodes", "bin.image:sub_1000", {"origin": NodeOrigin.PROXY}),
        ("nodes", "bin.image:sub_1000", {"kind": NodeKind.CLASS}),
        ("binary_ranges", "range", {"start": 0xFFF, "rva": -1}),
        ("binary_ranges", "range", {"rva": 1}),
        ("binary_ranges", "range", {"file_offset": -1}),
        ("binary_ranges", "range", {"file_offset": 49}),
        ("binary_source_mappings", "first", {"start": 0xFFF}),
        ("binary_source_mappings", "first", {"end": 0x1011}),
        ("binary_source_mappings", "first", {"end": 0x1001}),
        ("binary_source_mappings", "first", {"source_node_id": "bin.image:sub_1000"}),
        ("binary_source_mappings", "first", {"method": "guessed"}),
        ("binary_source_mappings", "first", {"line": 0}),
        ("binary_source_mappings", "first", {"line": -1}),
    ],
)
def test_snapshot_and_import_reject_the_same_invalid_binary_evidence(
    entrypoint: str, collection: str, key: str, changes: dict[str, Any]
) -> None:
    graph = evidence()
    rows = getattr(graph, collection)
    rows[key] = replace(rows[key], **changes)
    with pytest.raises(ValueError):
        if entrypoint == "snapshot":
            QueryEngine.from_snapshot(json.dumps(graph.to_snapshot()))
        else:
            GraphStore(CodeGraph()).add_binary_graph(graph)


@pytest.mark.mutation_fast
def test_snapshot_preserves_slice_boundaries_discontiguous_ranges_and_inline_mappings() -> None:
    graph = evidence()
    graph.binary_artifacts["image"] = replace(
        graph.binary_artifacts["image"], slice_offset=64, slice_size=24
    )
    row = replace(graph.binary_ranges["range"], file_offset=64)
    region = CodeUnit(
        "bin.image:region",
        "region",
        NodeKind.BINARY_REGION,
        SourceLocation("image", 0, 0),
        origin=NodeOrigin.BINARY,
    )
    graph.nodes[region.id] = region
    graph.binary_ranges = {
        row.id: row,
        "later": replace(
            row, id="later", node_id=region.id, start=0x1020, end=0x1028, rva=32, file_offset=80
        ),
    }
    first = replace(graph.binary_source_mappings["first"], start=row.start, end=row.end, line=1)
    graph.binary_source_mappings = {
        first.id: first,
        "anonymous": replace(
            first,
            id="anonymous",
            source_node_id=None,
            start=0x1001,
            end=0x1005,
            method="symbol",
            line=None,
        ),
        "inline": replace(
            first, id="inline", start=0x1002, end=0x1004, method="explicit", inline_depth=1
        ),
    }
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored._store._graph == graph
    for node in ("a:helper", "bin.image:sub_1000", region.id):
        assert restored.binary_ranges(node) == engine.binary_ranges(node)
    for address in (0x1000, 0x1002, 0x100F, 0x1010, 0x1020):
        assert restored.source_at_address("image", address) == engine.source_at_address(
            "image", address
        )
    assert len(restored.source_at_address("image", 0x1002)) == 3
    assert restored.source_at_address("image", row.end) == []
    assert restored.source_at_address("image", 64, address_kind="file_offset") == (
        restored.source_at_address("image", row.start)
    )


@pytest.mark.mutation_fast
def test_snapshot_reloads_binary_nodes_with_unknown_source_lines() -> None:
    engine = QueryEngine.from_graph(evidence())
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.binary_artifacts() == engine.binary_artifacts()
    assert restored.binary_ranges("a:helper") == engine.binary_ranges("a:helper")
    assert restored.source_at_address("image", 0x1001) == engine.source_at_address("image", 0x1001)
    binary = restored._store.unit("bin.image:sub_1000")
    assert binary is not None
    assert binary.location == SourceLocation("image", 0, 0)


def test_snapshot_reloads_generated_proxy_locations() -> None:
    owner = CodeUnit("app:owner", "owner", NodeKind.FUNCTION, SourceLocation("app.py", 1, 1))
    engine = QueryEngine.from_graph(
        CodeGraph(
            nodes={owner.id: owner}, edges=[CodeEdge(owner.id, "external:callee", EdgeKind.CALLS)]
        )
    )
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.unresolved_calls() == engine.unresolved_calls()
    assert restored.callees_of("owner") == engine.callees_of("owner")


def test_snapshot_reloads_unlocated_synthetic_nodes() -> None:
    node = CodeUnit(
        "synthetic",
        "synthetic",
        NodeKind.FUNCTION,
        SourceLocation("", 0, 0),
        origin=NodeOrigin.SYNTHETIC,
    )
    graph = CodeGraph(nodes={node.id: node})
    assert CodeGraph.from_snapshot(graph.to_snapshot()).nodes[node.id] == node


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "location",
    [
        SourceLocation("image", 0, 1),
        SourceLocation("image", -1, 0),
        SourceLocation("image", 0, 0, -1, 0),
    ],
)
def test_snapshot_rejects_malformed_binary_location_sentinels(location: SourceLocation) -> None:
    graph = evidence()
    node = graph.nodes["bin.image:sub_1000"]
    graph.nodes[node.id] = replace(node, location=location)
    with pytest.raises(ValueError, match="source location"):
        CodeGraph.from_snapshot(graph.to_snapshot())


def test_snapshot_still_rejects_zero_line_source_edge_locations() -> None:
    graph = CodeGraph(
        edges=[
            CodeEdge(
                "missing-a", "missing-b", EdgeKind.CALLS, location=SourceLocation("app.py", 0, 0)
            )
        ]
    )
    with pytest.raises(ValueError, match=r"edges\.location"):
        CodeGraph.from_snapshot(graph.to_snapshot())
