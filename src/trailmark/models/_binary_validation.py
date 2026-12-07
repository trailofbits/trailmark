"""Structural invariants shared by native evidence imports and snapshot reloads."""

from __future__ import annotations

from typing import TYPE_CHECKING

from trailmark.models.nodes import NodeKind, NodeOrigin

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph


def validate_binary_evidence(graph: CodeGraph) -> None:
    """Reject invalid native records without changing the graph or its indexes."""
    for key, artifact in graph.binary_artifacts.items():
        if (
            key != artifact.id
            or not isinstance(artifact.sha256, str)
            or len(artifact.sha256) != 64
            or any(c not in "0123456789abcdef" for c in artifact.sha256)
        ):
            raise ValueError("Malformed binary artifact identity")
    for key, row in graph.binary_ranges.items():
        artifact = graph.binary_artifacts.get(row.artifact_id)
        node = graph.nodes.get(row.node_id)
        if (
            key != row.id
            or artifact is None
            or node is None
            or node.origin != NodeOrigin.BINARY
            or node.kind not in (NodeKind.FUNCTION, NodeKind.BINARY_REGION)
            or not 0 <= row.start < row.end
            or row.start < artifact.image_base
            or row.rva != row.start - artifact.image_base
            or row.file_offset < artifact.slice_offset
            or row.file_offset + row.end - row.start > artifact.slice_offset + artifact.slice_size
        ):
            raise ValueError(f"Invalid binary range or endpoint: {key}")
    for key, mapping in graph.binary_source_mappings.items():
        row = graph.binary_ranges.get(mapping.range_id)
        source = graph.nodes.get(mapping.source_node_id) if mapping.source_node_id else None
        if (
            key != mapping.id
            or row is None
            or not row.start <= mapping.start < mapping.end <= row.end
            or (
                mapping.source_node_id is not None
                and (source is None or source.origin != NodeOrigin.SOURCE)
            )
            or mapping.method not in ("debug", "symbol", "explicit")
            or (mapping.line is not None and mapping.line <= 0)
        ):
            raise ValueError(f"Invalid binary source mapping endpoint or bounds: {key}")
