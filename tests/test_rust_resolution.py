"""Call-resolution diagnostics for the patterns reported in issue #73."""

from __future__ import annotations

from pathlib import Path

import pytest

from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.parse import parse_file
from trailmark.parsers.rust._scopes import resolve_calls
from trailmark.parsers.rust.parser import RustParser, parse_syntax_roots
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
@pytest.mark.parametrize("wrapper", [False, True])
def test_cfg_alternatives_keep_their_calls_and_do_not_choose_a_body(
    tmp_path: Path, wrapper: bool
) -> None:
    path = tmp_path / "variants.rs"
    source = (
        "fn first() {} fn second() {}\n"
        "#[cfg(unix)] fn select_impl() { first(); }\n"
        "#[cfg(windows)] fn select_impl() { second(); }\n"
        "fn run() { select_impl(); self::select_impl(); crate::select_impl(); }\n"
    )
    path.write_text(f"verus! {{ {source} }}" if wrapper else source)
    graph = parse_file(str(path), "rust")
    choices = [
        node
        for node in graph.nodes.values()
        if node.name == "select_impl" and node.kind.value == "function"
    ]
    assert [choice.location.start_line for choice in choices] == [2, 3]
    engine = QueryEngine.from_graph(graph)
    for choice, target in zip(choices, ("first", "second"), strict=True):
        (site,) = engine.call_sites(choice.id)
        assert site["location"]["start_line"] == choice.location.start_line
        assert site["bindings"][0]["target_id"] == f"variants:{target}"
    unresolved = engine.unresolved_calls("variants:run")
    assert len(unresolved) == 3
    by_name = {call["raw_target"]: call for call in unresolved}
    assert by_name["select_impl"]["confidence"] == "uncertain"
    assert by_name["select_impl"]["attributes"]["binding_blocked"] is True
    assert by_name["self::select_impl"]["confidence"] == "inferred"
    assert by_name["crate::select_impl"]["confidence"] == "inferred"


@pytest.mark.parametrize("kind", [EdgeKind.REFERENCES, EdgeKind.READS])
def test_call_resolution_preserves_other_unresolved_relationships(
    tmp_path: Path, kind: EdgeKind
) -> None:
    source = b"fn source() {}\nfn target() {}\n"
    path = tmp_path / "sample.rs"
    path.write_bytes(source)
    graph = RustParser().parse_file(str(path))
    (root,) = parse_syntax_roots(source, str(path))
    functions = {}
    for node in root.named_children:
        if node.type == "function_item":
            name = node.child_by_field_name("name")
            assert name is not None
            text = name.text
            assert text is not None
            functions[f"sample:{text.decode()}"] = node
    relationship = CodeEdge("sample:source", "target", kind)
    graph.edges.append(relationship)
    resolve_calls(graph, [], "sample", functions, source)
    assert graph.edges[-1] == relationship


@pytest.mark.mutation_fast
def test_syntax_roots_include_top_level_verus_without_opening_function_macros() -> None:
    source = (
        b"vstd::prelude::verus! { fn visible() {} }\n"
        b"fn host() { verus! { fn hidden() {} } }\n"
        b"opaque! { verus! { fn opaque() {} } }\n"
    )
    roots = parse_syntax_roots(source, "syntax.rs")
    assert len(roots) == 2
    assert roots[1].text == b"verus! { fn visible() {} }"
    pending = [roots[1]]
    names = []
    while pending:
        node = pending.pop()
        if node.type == "function_item":
            name = node.child_by_field_name("name")
            assert name is not None
            names.append(name.text)
        pending.extend(node.named_children)
    assert names == [b"visible"]


SOURCE = """\
struct Engine;
impl Engine { fn execute(&self) {} }
fn make() -> Result<Engine, ()> { Ok(Engine) }
fn local(engine: &Engine) {
    engine.execute();
    make().unwrap().execute();
    Engine::execute(engine);
}
fn standard(values: Vec<u64>) {
    values.clone(); values.len();
    values.first().unwrap(); values.first().expect("missing");
}
fn iterators(values: Vec<u64>) { values.iter().map(|x| *x).collect::<Vec<_>>(); }
fn conversions(value: u64) { value.into(); value.try_into(); TokenId::try_from(value); }
fn external() { UdpSocket::bind("127.0.0.1:0"); prost_build::Config::new(); }
fn builders() { Action::builder().timestamp(0); }
enum ActionKind { Deposit(u64), Withdraw }
fn constructors() { ActionKind::Deposit(1); ActionKind::Withdraw; Ok(1); Err(()); }
"""


@pytest.fixture
def engine(tmp_path: Path) -> QueryEngine:
    path = tmp_path / "patterns.rs"
    path.write_text(SOURCE)
    return QueryEngine.from_graph(parse_file(str(path)))


@pytest.mark.parametrize(
    ("caller", "callees"),
    [
        ("local", {"execute", "unwrap"}),
        ("standard", {"clone", "len", "first", "unwrap", "expect"}),
        ("iterators", {"iter", "map", "collect"}),
        ("conversions", {"into", "try_into", "try_from"}),
        ("external", {"bind", "new"}),
        ("builders", {"builder", "timestamp"}),
        ("constructors", {"Deposit", "Ok", "Err"}),
    ],
)
def test_reported_rust_patterns_remain_visible(
    engine: QueryEngine, caller: str, callees: set[str]
) -> None:
    rows = engine.unresolved_calls(caller)
    assert {row["callee"] for row in rows} == callees
    assert all(row["source"] == f"patterns:{caller}" for row in rows)
    assert all(row["location"]["file_path"].endswith("patterns.rs") for row in rows)
    assert all(row["location"]["start_line"] >= 1 for row in rows)


def test_return_type_metadata_does_not_resolve_chained_receiver(engine: QueryEngine) -> None:
    assert engine.type_references("make")[0]["name"] == "Result<Engine, ()>"
    assert "patterns:make" in {row["id"] for row in engine.callees_of("local")}
    rows = engine.unresolved_calls("local")
    assert {row["raw_target"] for row in rows} == {
        "engine.execute",
        "make().unwrap().execute",
        "make().unwrap",
    }
    assert engine.paths_between("local", "Engine.execute") == [
        ["patterns:local", "patterns:Engine.execute"]
    ]
    # Only the explicit Engine::execute call connects this implementation.
    assert len([row for row in rows if row["callee"] == "execute"]) == 2


def test_opaque_macros_are_outside_diagnostic_denominator(tmp_path: Path) -> None:
    path = tmp_path / "opaque.rs"
    path.write_text(
        "fn helper() {} fn caller() { helper(); } opaque! { fn hidden() { unknown(); } }"
    )
    engine = QueryEngine.from_graph(parse_file(str(path)))
    report = engine.call_resolution()
    assert report["call_sites"] == report["resolved_call_sites"] == 1
    assert report["unresolved_call_sites"] == 0
    assert engine.callees_of("hidden") == []
    assert not any(node["name"] == "hidden" for node in engine.reachable_from("caller"))


def test_unresolved_value_receivers_do_not_reach_the_local_implementation(tmp_path: Path) -> None:
    path = tmp_path / "patterns.rs"
    path.write_text(SOURCE.replace("Engine::execute(engine);", ""))
    engine = QueryEngine.from_graph(parse_file(str(path)))
    assert engine.paths_between("local", "Engine.execute") == []
    assert "patterns:Engine.execute" not in {n["id"] for n in engine.reachable_from("local")}
    assert len(engine.unresolved_calls("local")) == 3


@pytest.mark.mutation_fast
@pytest.mark.parametrize("local", [False, True])
def test_cfg_items_block_fallback_to_imported_or_outer_function(
    tmp_path: Path, local: bool
) -> None:
    path = tmp_path / "choices.rs"
    choices = "#[cfg(unix)] fn pick() {} #[cfg(windows)] fn pick() {}"
    if local:
        path.write_text(f"fn pick() {{}} fn run() {{ {{ {choices} pick(); }} pick(); }}\n")
    else:
        path.write_text(
            "mod lib { pub fn pick() {} pub fn other() {} } use lib::*;\n"
            f"{choices} fn run() {{ pick(); other(); }}\n"
        )
    engine = QueryEngine.from_graph(parse_file(str(path), "rust", strict=True))
    first, second = (s for s in engine.call_sites("choices:run") if s["execution"] == "call")
    assert first["bindings"][0]["target_id"].startswith("proxy.")
    assert second["bindings"][0]["target_id"] == ("choices:pick" if local else "choices.lib:other")
