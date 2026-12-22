"""Sway calls through nominal struct types and typed self fields."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeOrigin
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

_BUFFER = """struct Buffer<T> { value: T, }
impl<T> Buffer<T> {
    fn new(value: T) -> Self { Self { value: value } }
    fn last(self) -> T { self.value }
}
"""


@pytest.mark.mutation_fast
def test_sway_typed_fields_self_and_associated_calls(tmp_path: Path) -> None:
    source = tmp_path / "bag.sw"
    source.write_text(
        "library;\n"
        "use ::helpers::{first, last};\n"
        + _BUFFER
        + """
struct Bag<T> { buf: Buffer<T>, }
impl<T> Bag<T> {
    fn make(value: T) -> Self { Self { buf: Buffer::new(value) } }
    fn last(self) -> T { self.buf.last() }
}
impl<T> From<T> for Bag<T> {
    fn from(value: T) -> Self { Self::make(value) }
}
"""
    )
    graph = parse_file(str(source), "sway", strict=True)
    assert graph.dependencies == ["::helpers::{first, last}"]
    imports = [e for e in graph.edges if e.kind == EdgeKind.IMPORTS]
    assert len(imports) == 1
    assert imports[0].location and imports[0].location.start_line == 2
    assert imports[0].target_id == graph.dependencies[0]
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert {(e.source_id, e.target_id) for e in calls} == {
        ("bag:Bag.make", "bag:Buffer.new"),
        ("bag:Bag.last", "bag:Buffer.last"),
        ("bag:From<T>.from", "bag:Bag.make"),
    }
    assert all(e.confidence == EdgeConfidence.INFERRED for e in calls)
    [site] = QueryEngine.from_graph(graph).call_sites("bag:Bag.last")
    assert site["syntax"] == "self.buf.last()"
    assert [binding["target_id"] for binding in site["bindings"]] == ["bag:Buffer.last"]


@pytest.mark.mutation_fast
def test_sway_generic_local_and_unknown_receivers_do_not_bind(tmp_path: Path) -> None:
    source = tmp_path / "bag.sw"
    source.write_text(
        "library;\n"
        + _BUFFER
        + """
struct Bag<Buffer> { buf: Buffer, }
impl<Buffer> Bag<Buffer> {
    fn read(self) { self.buf.last(); }
    fn create() { Buffer::new(1); }
}
fn generic<Buffer>() { Buffer::new(1); }
fn shadow() { use other::Buffer; Buffer::new(1); }
fn external(item: Foreign) { item.buf.last(); other::Buffer::new(1); }
fn wrong_form() { Buffer::new(); Buffer::last(); }
"""
    )
    graph = parse_file(str(source), "sway", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 8
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "implementations",
    [
        "impl Buffer<u64> { fn new() {} }",
        "impl<T> Buffer<T> where T: Copy { fn new() {} }",
        "impl<T> Make for Buffer<T> { fn new() {} }",
        "impl<T> Buffer<T> { fn new() {} } impl<T> Make for Buffer<T> { fn new() {} }",
        "impl<T> Buffer<T> { fn new() {} } impl<T> Buffer<T> { fn new() {} }",
    ],
)
def test_sway_specialized_and_competing_impls_do_not_bind(
    tmp_path: Path, implementations: str
) -> None:
    source = tmp_path / "bag.sw"
    source.write_text(
        "library;\nstruct Buffer<T> { value: T, }\n"
        f"{implementations}\n"
        "fn run() { Buffer::new(); }\n"
    )
    graph = parse_file(str(source), "sway", strict=True)
    [call] = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(call.attributes)["raw_target"] == "Buffer::new"
