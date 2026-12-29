"""Rust signature dependencies follow lexical type scopes, including local items."""

from pathlib import Path

import pytest

from trailmark.analysis.proxies import materialize_type_use_edges
from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _uses(graph: CodeGraph) -> list[tuple[str, str]]:
    # Re-running generic name resolution must not add a shadowed target.
    materialize_type_use_edges(graph)
    uses = [e for e in graph.edges if e.kind == EdgeKind.TYPE_USES]
    assert all(e.confidence == EdgeConfidence.CERTAIN for e in uses)
    return sorted((e.source_id, e.target_id) for e in uses)


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("ty", ["Item", "&Item"])
def test_nested_signature_selects_the_block_item(tmp_path: Path, before: bool, ty: str) -> None:
    path = tmp_path / "app.rs"
    item = "struct Item(String);"
    inner = f"fn inner(x: {ty}) -> usize {{ x.0.len() }}"
    body = item + inner if before else inner + item
    path.write_text(
        "struct Item(u64);"
        f"fn outer(x: {ty}) -> u64 {{ {body} x.0 }}"
        f"fn sibling(x: {ty}) -> u64 {{ x.0 }}"
    )
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert _uses(graph) == [
        ("app:outer", "app:Item"),
        ("app:outer.inner", "app:outer.Item"),
        ("app:sibling", "app:Item"),
    ]
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.type_references("app:outer.inner")[0]["name"] == ty


def test_adjacent_blocks_keep_distinct_type_identities(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    source = """\
struct Item;
fn outer() {
    { struct Item; fn first(x: Item) -> Item { x } }
    {
        fn second(_: Option<(&Item, [Item; 2])>) -> Option<Item> { None }
        enum Item { Second }
    }
    fn after(_: Item, _: &Item) {}
    fn qualified(_: crate::Item, _: &crate::Item) {}
}
"""
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    assert "app:outer.qualified" in graph.nodes
    assert _uses(graph) == [
        ("app:outer.after", "app:Item"),
        ("app:outer.first", "app:outer.Item"),
        ("app:outer.second", f"app:outer.Item@{source.index('enum Item')}"),
    ]


@pytest.mark.parametrize(
    "shadow",
    [
        "type Item = String;",
        "use crate::types::{Other as Item};",
        "use crate::types::*;",
        "union Item { x: u64, y: i64 }",
        "#[cfg(any())] struct Item;",
        "#[cfg(test)] struct Item; #[cfg(not(test))] struct Item;",
    ],
)
def test_unresolved_nearer_type_blocks_outer_fallback(tmp_path: Path, shadow: str) -> None:
    path = tmp_path / "app.rs"
    path.write_text(f"""\
struct Item;
mod types {{ pub struct Item; pub struct Other; }}
fn outer() {{
    fn bare(_: Item) {{}}
    fn wrapped(_: Vec<&Item>) {{}}
    {shadow}
}}
fn steady(_: Item, _: &Item) {{}}
""")
    graph = parse_file(str(path), strict=True)
    assert {"app:outer.bare", "app:outer.wrapped"} <= graph.nodes.keys()
    assert _uses(graph) == [("app:steady", "app:Item")]


def test_inner_type_beats_outer_generic_but_not_inner_generic(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    path.write_text("""\
struct Item;
fn outer<Item>() {
    struct Item(String);
    fn local(x: &Item) -> usize { x.0.len() }
    fn generic<Item>(x: &Item) -> &Item { x }
    mod nested {
        pub struct Item;
        fn read(_: &Item) {}
    }
}
""")
    graph = parse_file(str(path), strict=True)
    assert "app:outer.generic" in graph.nodes
    assert _uses(graph) == [
        ("app:outer.local", "app:outer.Item"),
        ("app:outer.nested.read", "app:outer.nested.Item"),
    ]


def test_nonshadowing_import_and_value_preserve_type_lookup(tmp_path: Path) -> None:
    (tmp_path / "model.rs").write_text("pub struct Remote;")
    (tmp_path / "app.rs").write_text("""\
mod model;
use model::Remote;
struct Item { value: i32 }
fn outer() {
    fn Item() {}
    fn local(x: &Item, _: Remote) -> i32 { x.value }
}
""")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert _uses(graph) == [
        ("app:outer.local", "app:Item"),
        ("app:outer.local", "model:Remote"),
    ]


def test_block_does_not_export_its_only_type_to_another_function(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    path.write_text("""\
fn outer() {
    struct Only;
    fn local(_: &Only) {}
}
fn other() {
    use std::string::String as Only;
    fn nested(_: Only) {}
}
""")
    graph = parse_file(str(path), strict=True)
    assert "app:other.nested" in graph.nodes
    assert _uses(graph) == [("app:outer.local", "app:outer.Only")]


def test_local_decisions_survive_snapshot_and_later_type_linking(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    path.write_text("""\
mod model;
use model::Remote;
struct Item;
struct Key;
fn outer() {
    type Item = String;
    struct Key;
    fn read(key: Key, _: Item, _: Remote) -> Key { key }
    fn other(_: &Key) {}
}
fn steady(_: Key) {}
""")
    graph = parse_file(str(path), strict=True)
    assert _uses(graph) == [
        ("app:outer.other", "app:outer.Key"),
        ("app:outer.read", "app:outer.Key"),
        ("app:steady", "app:Key"),
    ]
    attrs = {k: dict(unit.attributes) for k, unit in graph.nodes.items()}
    assert attrs["app:outer.read"]["rust_scoped_type_names"] == "Item Key"
    assert "rust_scoped_type_names" not in attrs["app:outer.other"]
    assert "rust_scoped_type_names" not in attrs["app:steady"]

    restored = CodeGraph.from_snapshot(graph.to_snapshot(), verify_sources=True)
    remote = tmp_path / "model.rs"
    remote.write_text("pub struct Remote;")
    restored.merge(parse_file(str(remote), strict=True))
    expected = sorted([*_uses(graph), ("app:outer.read", "model:Remote")])
    assert _uses(restored) == expected
    assert _uses(CodeGraph.from_snapshot(restored.to_snapshot())) == expected

    foreign = tmp_path / "foreign.py"
    foreign.write_text("class Item: pass\nclass Remote: pass\n")
    mixed = CodeGraph(language="polyglot")
    mixed.merge(CodeGraph.from_snapshot(graph.to_snapshot()))
    mixed.merge(parse_file(str(foreign), strict=True))
    assert _uses(mixed) == sorted([*_uses(graph), ("app:outer.read", "foreign:Remote")])


def test_raw_spelling_and_local_item_outrank_glob(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    path.write_text("""\
mod types { pub struct Item; }
struct Item;
fn outer() {
    use crate::types::*;
    struct r#Item;
    fn read(a: Item, _: &r#Item) -> Item { a }
}
""")
    graph = parse_file(str(path), strict=True)
    assert _uses(graph) == [("app:outer.read", "app:outer.r#Item")]


@pytest.mark.parametrize("binding", ["use crate::model::Item;", "use super::model::*;"])
def test_unambiguous_bare_import_still_links(tmp_path: Path, binding: str) -> None:
    path = tmp_path / "app.rs"
    path.write_text(f"""\
mod model {{ pub struct Item; }}
mod reader {{
    {binding}
    fn bare(_: Item) {{}}
    fn wrapped(_: &Item) {{}}
}}
""")
    graph = parse_file(str(path), strict=True)
    assert _uses(graph) == [("app.reader:bare", "app.model:Item")]
    assert "rust_scoped_type_names" not in dict(graph.nodes["app.reader:bare"].attributes)


def test_block_ends_before_an_unrelated_prelude_type(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    path.write_text("""\
fn outer() {
    struct String;
    fn local(_: &String) {}
}
fn plain(x: String) -> usize { x.len() }
""")
    graph = parse_file(str(path), strict=True)
    assert "app:plain" in graph.nodes
    assert _uses(graph) == [("app:outer.local", "app:outer.String")]


def test_impl_parameter_hides_module_type_only_until_a_closer_item(tmp_path: Path) -> None:
    path = tmp_path / "app.rs"
    path.write_text("""\
struct Item;
struct Bag<T>(T);
impl<Item> Bag<Item> {
    fn read(_: Item, _: &Item) {
        struct Item;
        fn local(_: Item) {}
    }
}
fn ordinary(_: Item) {}
""")
    graph = parse_file(str(path), strict=True)
    assert dict(graph.nodes["app:Bag.read"].attributes)["rust_scoped_type_names"] == "Item"
    assert _uses(graph) == [
        ("app:Bag.read.local", "app:Bag.read.Item"),
        ("app:ordinary", "app:Item"),
    ]
