"""Verus clauses belong to the function declaration that contains them."""

from pathlib import Path

import pytest

from trailmark.models import (
    Annotation,
    AnnotationKind,
    EdgeKind,
    NodeKind,
    NodeOrigin,
    SourceLocation,
)
from trailmark.parse import parse_directory, parse_file
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.rust._verus import proof_callees
from trailmark.parsers.rust.parser import RustParser, parse_syntax_roots
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_verus_keeps_whole_clauses_and_original_ranges(tmp_path: Path) -> None:
    path = tmp_path / "sample.rs"
    path.write_text("""\
// π
verus! {
    proof fn run(x: int)
        requires
            valid(x),
            x < 10,
        ensures x >= 1,
        decreases x,
    { body(); }
    fn body() {}
}
""")
    graph = parse_file(str(path), "rust", strict=True)
    assert graph.annotations == {
        "sample:run": [
            Annotation(
                AnnotationKind.PRECONDITION,
                "requires\n            valid(x),\n            x < 10,",
                "parser:verus",
                location=SourceLocation(str(path), 4, 6, 8, 19),
            ),
            Annotation(
                AnnotationKind.POSTCONDITION,
                "ensures x >= 1,",
                "parser:verus",
                location=SourceLocation(str(path), 7, 7, 8, 23),
            ),
            Annotation(
                AnnotationKind.TERMINATION,
                "decreases x,",
                "parser:verus",
                location=SourceLocation(str(path), 8, 8, 8, 20),
                keyword="decreases",
            ),
        ]
    }
    engine = QueryEngine.from_graph(graph)
    (site,) = engine.call_sites("sample:run")
    assert site["location"]["start_line"] == 9
    assert [b["target_id"] for b in site["bindings"]] == ["sample:body"]


def test_verus_resolver_receives_only_direct_proof_callees() -> None:
    source = b"""\
verus! {
    fn check(x: T) requires x.valid() && ok(x), {
        proof { lemmas::prove::<T>(x.view()); (callback())(x); }
    }
}
"""
    _, root = parse_syntax_roots(source, "sample.rs")
    owner = next(n for n in walk_owned(root) if n.type == "function_item")
    assert [(head.text, path, region) for head, path, region in proof_callees(owner, source)] == [
        (b"ok", ("ok",), "contract"),
        (b"lemmas::prove", ("lemmas", "prove"), "proof"),
        (b"callback", ("callback",), "proof"),
    ]


def test_verus_methods_keep_their_distinct_contracts(tmp_path: Path) -> None:
    path = tmp_path / "sample.rs"
    path.write_text("""\
verus! {
    struct A {}
    struct B {}
    impl A { fn check(&self) requires true, {} }
    impl B { fn check(&self) ensures false, {} }
    trait T { fn check(&self) requires false, {} }
}
""")
    graph = parse_file(str(path), "rust", strict=True)
    assert {key: [a.description for a in items] for key, items in graph.annotations.items()} == {
        "sample:A.check": ["requires true,"],
        "sample:B.check": ["ensures false,"],
        "sample:T.check": ["requires false,"],
    }


def test_verus_excludes_non_declaration_and_empty_clauses(tmp_path: Path) -> None:
    path = tmp_path / "sample.rs"
    path.write_text("""\
fn regular() { let note = "requires true ensures true"; }
// verus! { fn fake() requires true {} }
verus! {
    trait NoContract { fn absent(); }
    fn $placeholder() requires true;
    pub assume_specification [other::check](x: int);
    fn body() {
        while false ensures true {}
        let closed = |x: int| requires x >= 0, ensures true, { x };
    }
    fn empty() requires /* only a note */, ensures {}
}
""")
    graph = parse_file(str(path), "rust", strict=True)
    assert {"sample:regular", "sample:body", "sample:empty"} <= graph.nodes.keys()
    (closure,) = [key for key in graph.nodes if key.startswith("sample:body.$lambda@")]
    assert set(graph.annotations) == {"sample:body", closure}
    assert [(a.kind, a.description) for a in graph.annotations[closure]] == [
        (AnnotationKind.PRECONDITION, "requires x >= 0,"),
        (AnnotationKind.POSTCONDITION, "ensures true,"),
    ]
    (loop,) = graph.annotations["sample:body"]
    assert (loop.scope, loop.kind, loop.description) == (
        "loop",
        AnnotationKind.POSTCONDITION,
        "ensures true",
    )
    assert all(n.kind != NodeKind.SPECIFICATION for n in graph.nodes.values())


def test_verus_aliases_skip_empty_and_non_module_blocks(tmp_path: Path) -> None:
    path = tmp_path / "aliases.rs"
    path.write_text("""\
use verus as v;
v!{}
const _: () = { use verus as local; local! { fn hidden() {} } };
v! {fn visible() requires true {}}
""")
    _, visible = parse_syntax_roots(path.read_bytes(), str(path))
    assert visible.text == b"fn visible() requires true {}"
    graph = parse_file(str(path), "rust", strict=True)
    assert set(graph.annotations) == {"aliases:visible"}
    assert "aliases:hidden" not in graph.nodes


def test_bodyless_contracts_are_visible_without_creating_call_targets(tmp_path: Path) -> None:
    path = tmp_path / "spec.rs"
    path.write_text("""\
verus! {
    trait T { fn check(&self) requires true ensures true; }
    pub assume_specification [other::check](x: int) ensures x > 0,;
    pub broadcast axiom fn split(x: int) -> (tracked (a, b): (int, int))
        requires x > 0,
        ensures a + b == x,;
    pub uninterp spec fn opaque(x: int) -> int;
    fn local() { split(2); other::check(1); }
}
""")
    (tmp_path / "client.rs").write_text("fn external() { split(1); }")
    graph = parse_directory(str(tmp_path), language="rust", strict=True)
    specs = {u.name: u for u in graph.nodes.values() if u.kind == NodeKind.SPECIFICATION}
    assert {key: dict(u.attributes)["declaration_role"] for key, u in specs.items()} == {
        "check": "signature",
        "other::check": "assume_specification",
        "split": "axiom",
    }
    assert all(dict(unit.attributes)["declaration_only"] is True for unit in specs.values())
    assert specs["check"].id == "spec:T.check#specification"
    assert specs["split"].return_type and specs["split"].return_type.name == "(int, int)"
    assert [p.name for p in specs["other::check"].parameters] == ["x"]
    assert {u.id for u in specs.values()} == set(graph.annotations)
    assert [a.description for a in graph.annotations[specs["split"].id]] == [
        "requires x > 0,",
        "ensures a + b == x,",
    ]
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    for unit in specs.values():
        assert restored.annotations_of(unit.id) == engine.annotations_of(unit.id)
        assert restored.call_sites(unit.id) == []


def test_signatures_and_definitions_never_replace_each_other(tmp_path: Path) -> None:
    path = tmp_path / "both.rs"
    path.write_text("""\
verus! {
    axiom fn run(i: int) requires i > 0;
    fn run(i: int) ensures true { }
    axiom fn run(i: int) requires i > 1;
    fn start() { run(2); }
}
""")
    graph = parse_file(str(path), "rust", strict=True)
    assert len(graph.annotations) == 3
    assert graph.nodes["both:run"].kind == NodeKind.FUNCTION
    assert graph.annotations["both:run"][0].description == "ensures true"
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.CALLS] == ["both:run"]


def test_verus_aliases_keep_scopes_and_byte_positions(tmp_path: Path) -> None:
    path = tmp_path / "alias.rs"
    path.write_text("""\
use verus as v;
fn host() {}
v! { proof fn first() requires true { host(); } }
v! { proof fn second() { first(); } }
mod nested {
    use vstd::prelude::{verus as block};
    block! { fn inner() ensures true {} }
    v! { fn hidden() {} }
}
other::v! { fn unrelated() {} }
""")
    graph = parse_file(str(path), "rust", strict=True)
    assert set(graph.annotations) == {"alias:first", "alias.nested:inner"}
    assert {"alias.nested:hidden", "alias:unrelated"}.isdisjoint(graph.nodes)
    assert graph.annotations["alias:first"][0].location == SourceLocation(str(path), 3, 3, 22, 35)
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS} == {
        ("alias:first", "alias:host"),
        ("alias:second", "alias:first"),
    }
    assert len(parse_syntax_roots(path.read_bytes(), str(path))) == 4


@pytest.mark.parametrize(
    "prefix",
    [
        "use other::verus as v;",
        "use verus as v; use other as v;",
        "use verus as v; macro_rules! v { () => {} }",
        "use unrelated::verus; use verus as v;",
        "#[cfg(test)] /* conditional */ use verus as v;",
        "",
    ],
)
def test_aliases_require_a_unique_local_import(tmp_path: Path, prefix: str) -> None:
    parser = RustParser()
    path = tmp_path / "aliases.rs"
    path.write_text("use verus as v; v! { fn visible() {} }")
    assert "aliases:visible" in parser.parse_file(str(path)).nodes
    path.write_text(f"{prefix}\nv! {{ fn skipped() requires true {{}} }}")
    assert "aliases:skipped" not in parser.parse_file(str(path)).nodes
    assert len(parse_syntax_roots(path.read_bytes(), str(path))) == 1


def test_verus_requires_an_intact_original_header(tmp_path: Path) -> None:
    path = tmp_path / "sample.rs"
    path.write_text("""\
verus! {
    fn unterminated() requires true
    fn good() requires true ensures true { ?? }
    fn malformed(x: ) requires true ensures true {}
    fn invalid() requires 1 < , ensures false {}
}
verus! { fn masked() requires true && verus!(test()) ensures false {} }
""")
    graph = parse_file(str(path), "rust")
    assert graph.parse_diagnostics
    assert set(graph.annotations) == {"sample:good"}
    assert [a.description for a in graph.annotations["sample:good"]] == [
        "requires true",
        "ensures true",
    ]
