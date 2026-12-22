"""Qualified calls navigate to visible local implementation declarations."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind, NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_public_items_and_unit_variants_keep_the_following_function(tmp_path: Path) -> None:
    path = tmp_path / "items.cairo"
    path.write_text(
        "pub mod constants;\n"
        "pub use constants::ONE;\n"
        "pub struct Point { pub x: u64, pub(crate) y: u64, }\n"
        "pub enum Rounding { Floor, Ceil, Other: u64 }\n"
        "/// Round a value.\n"
        "pub fn round(x: u64) -> u64 { helper(x) }\n"
        "fn helper(x: u64) -> u64 { x }\n"
        "pub trait Operation<T> { fn apply(value: T) -> T; }\n"
        "pub impl Round of Operation<u64> { fn apply(value: u64) -> u64 { round(value) } }\n"
    )
    graph = parse_file(str(path), "cairo", strict=True)
    assert graph.nodes["items:constants"].kind == NodeKind.MODULE
    assert graph.nodes["items:Point"].kind == NodeKind.STRUCT
    assert graph.nodes["items:Rounding"].kind == NodeKind.ENUM
    assert graph.nodes["items:round"].docstring == "Round a value."
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS} == {
        ("items:round", "items:helper"),
        ("items:Round.apply", "items:round"),
    }


@pytest.mark.mutation_fast
def test_crate_module_paths_and_aliases_select_public_siblings(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "lib.cairo").write_text("pub mod math; mod search;\n")
    (src / "math.cairo").write_text(
        "pub fn average<T>(x: T, y: T) -> T { x }\npub(crate) fn incr(x: u64) -> u64 { x + 1 }\n"
    )
    (tmp_path / "math.cairo").write_text("pub fn average() {}\n")
    (src / "search.cairo").write_text(
        "pub use crate::{math as numbers};\n"
        "fn run() { numbers::average(1, 2); crate::math::incr(1); }\n"
        "fn shadowed() { use external::numbers; numbers::average(1, 2); }\n"
        "fn generic<numbers>() { numbers::average(1, 2); }\n"
        "mod inner { fn nested() { numbers::average(1, 2); } }\n"
    )
    graph = parse_directory(str(tmp_path), "cairo", strict=True)
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.IMPORTS] == [
        ("src.search", "src.math")
    ]
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 5
    assert {e.target_id for e in calls if e.source_id == "src.search:run"} == {
        "src.math:average",
        "src.math:incr",
    }
    assert all(
        e.confidence == EdgeConfidence.INFERRED
        if e.source_id == "src.search:run"
        else graph.nodes[e.target_id].origin == NodeOrigin.PROXY
        for e in calls
    )
    assert [
        b["target_id"]
        for site in QueryEngine.from_graph(graph).call_sites("src.search:run")
        for b in site["bindings"]
    ] == ["src.math:average", "src.math:incr"]


@pytest.mark.mutation_fast
def test_crate_paths_exclude_private_ambiguous_and_inline_modules(tmp_path: Path) -> None:
    (tmp_path / "lib.cairo").write_text(
        "mod math; mod other; mod inline { pub fn helper() {} }\n"
        "use crate::math as pick; use crate::other as pick;\n"
        "fn run() { crate::math::secret(); pick::helper(); crate::math::duplicate();\n"
        "    crate::inline::helper(); crate::unlisted::helper(); }\n"
    )
    (tmp_path / "math.cairo").write_text(
        "fn secret() {} pub fn helper() {} pub fn duplicate() {} pub fn duplicate() {}\n"
    )
    for name in ("other", "inline", "unlisted"):
        (tmp_path / f"{name}.cairo").write_text("pub fn helper() {}\n")
    graph = parse_directory(str(tmp_path), "cairo", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 5
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)


@pytest.mark.mutation_fast
def test_qualified_impl_calls_resolve_through_super_imports(tmp_path: Path) -> None:
    source = tmp_path / "packing.cairo"
    source.write_text(
        "trait Packing { fn pack(value: u128) -> u128; }\n"
        "impl StorePacking of Packing { fn pack(value: u128) -> u128 { value } }\n"
        "mod tests {\n"
        "  use super::{Packing, StorePacking};\n"
        "  fn run() -> u128 { StorePacking::pack(1) }\n"
        "}\n"
    )

    graph = parse_file(str(source), language="cairo", strict=True)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)

    assert (call.source_id, call.target_id) == ("packing:tests.run", "packing:StorePacking.pack")
    assert call.location is not None
    assert call.location.start_line == 5


@pytest.mark.mutation_fast
def test_qualified_calls_respect_import_alias_shadowing(tmp_path: Path) -> None:
    source = tmp_path / "packing.cairo"
    source.write_text(
        "trait Packing { fn pack(value: u128) -> u128; }\n"
        "impl StorePacking of Packing { fn pack(value: u128) -> u128 { value } }\n"
        "mod tests {\n"
        "  use external::Packing as StorePacking;\n"
        "  fn run() -> u128 { StorePacking::pack(1) }\n"
        "}\n"
    )

    graph = parse_file(str(source), language="cairo", strict=True)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)

    assert call.target_id != "packing:StorePacking.pack"
    assert graph.nodes[call.target_id].origin.value == "proxy"


@pytest.mark.mutation_fast
@pytest.mark.parametrize("parameters", ["StorePacking", "T, impl StorePacking: Packing<T>"])
def test_generic_path_heads_do_not_bind_same_name_local_impl(
    tmp_path: Path, parameters: str
) -> None:
    source = tmp_path / "packing.cairo"
    source.write_text(
        "trait Packing<T> { fn pack(value: T) -> T; }\n"
        "impl StorePacking of Packing<u128> { fn pack(value: u128) -> u128 { value } }\n"
        f"fn run<{parameters}>() {{ StorePacking::pack(1); }}\n"
    )

    graph = parse_file(str(source), language="cairo", strict=True)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)

    assert call.target_id != "packing:StorePacking.pack"
    assert graph.nodes[call.target_id].origin.value == "proxy"


@pytest.mark.mutation_fast
def test_function_local_imports_do_not_leak_to_sibling_functions(tmp_path: Path) -> None:
    source = tmp_path / "scopes.cairo"
    source.write_text(
        "mod target { fn helper() {} }\n"
        "mod decoy { fn helper() {} }\n"
        "use target as Selected;\n"
        "fn first() { use decoy as Selected; Selected::helper(); }\n"
        "fn second() { Selected::helper(); }\n"
    )

    graph = parse_file(str(source), language="cairo", strict=True)

    assert {
        (edge.source_id, edge.target_id) for edge in graph.edges if edge.kind == EdgeKind.CALLS
    } == {("scopes:first", "scopes:decoy.helper"), ("scopes:second", "scopes:target.helper")}


def test_child_modules_require_explicit_parent_paths_or_imports(tmp_path: Path) -> None:
    source = tmp_path / "modules.cairo"
    source.write_text(
        "mod target { fn helper() {} }\n"
        "use target as Selected;\n"
        "mod child {\n"
        "  fn inherited_alias() { Selected::helper(); }\n"
        "  fn inherited_item() { target::helper(); }\n"
        "  fn explicit_parent() { super::target::helper(); }\n"
        "}\n"
    )

    graph = parse_file(str(source), language="cairo", strict=True)
    calls = {edge.source_id: edge.target_id for edge in graph.edges if edge.kind == EdgeKind.CALLS}

    assert calls["modules:child.explicit_parent"] == "modules:target.helper"
    assert graph.nodes[calls["modules:child.inherited_alias"]].origin.value == "proxy"
    assert graph.nodes[calls["modules:child.inherited_item"]].origin.value == "proxy"
