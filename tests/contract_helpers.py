"""Assertions shared across source contract frontends."""

from pathlib import Path

from trailmark.models import CodeGraph, SourceLocation
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine


def source_slice(data: bytes, location: SourceLocation) -> str:
    starts = [0, *(i + 1 for i, b in enumerate(data) if b == 10)]
    assert location.start_col is not None and location.end_col is not None
    start = starts[location.start_line - 1] + location.start_col
    end = starts[location.end_line - 1] + location.end_col
    return data[start:end].decode()


def parse_clauses(path: Path, source: str, *, strict: bool = True) -> CodeGraph:
    """Require exact byte slices and verify each annotation through a source-checked snapshot."""
    data = source.encode()
    path.write_bytes(data)
    graph = parse_file(str(path), strict=strict)
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    for owner, annotations in graph.annotations.items():
        assert owner in graph.nodes
        positions = []
        for a in annotations:
            assert a.requirement is a.constraint is None
            assert a.location is not None and a.location.file_path == str(path)
            assert source_slice(data, a.location) == a.description
            positions.append((a.location.start_line, a.location.start_col))
            if a.scope:
                assert a.enclosing_location is not None
            if a.enclosing_location:
                assert a.description in source_slice(data, a.enclosing_location)
        assert positions == sorted(positions)
        assert restored.annotations_of(owner) == engine.annotations_of(owner)
        assert restored.check_preconditions(owner) == []
    return graph


def clauses(graph: CodeGraph, owner: str) -> list[tuple[str, str | None, str]]:
    return [(a.kind.value, a.scope, a.description) for a in graph.annotations[owner]]
