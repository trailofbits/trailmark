"""Contract attributes, macros and verification calls in ordinary Rust syntax."""

from pathlib import Path

import pytest

from tests.contract_helpers import clauses, parse_clauses, source_slice
from tests.parse_work import parse_work
from trailmark.models import AnnotationKind, NodeKind
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_rust_imports_aliases_and_nested_guards(tmp_path: Path) -> None:
    source = """\
use ::hax_lib::{self as h, requires as pre};
use kani::{self as k, assume as presume};
#[cfg(feature = "verify")]
#[cfg_attr(test, cfg_attr(all(foo, bar), k::ensures(|r| *r >= x)), kani::requires(x > 0))]
#[pre(x < 20)]
/* π */ #[::kani::modifies(x, y)]
fn f(x: u32) {
    k::assume(x > 0);
    presume(true);
    kani::assert(x == 1, "valid");
    kani::check(x > 1, "valid");
    h::assert!(x == 1);
    h::assume!(x > 0);
    while x > 10 {
        h::loop_invariant!(x > 1);
        h::loop_decreases!(x);
    }
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert clauses(graph, "sample:f") == [
        ("postcondition", None, "k::ensures(|r| *r >= x)"),
        ("precondition", None, "kani::requires(x > 0)"),
        ("precondition", None, "#[pre(x < 20)]"),
        ("frame", None, "#[::kani::modifies(x, y)]"),
        ("assumption", "body", "k::assume(x > 0)"),
        ("assumption", "body", "presume(true)"),
        ("assertion", "body", 'kani::assert(x == 1, "valid")'),
        ("assertion", "body", 'kani::check(x > 1, "valid")'),
        ("assertion", "body", "h::assert!(x == 1)"),
        ("assumption", "body", "h::assume!(x > 0)"),
        ("invariant", "loop", "h::loop_invariant!(x > 1)"),
        ("termination", "loop", "h::loop_decreases!(x)"),
    ]
    annotations = graph.annotations["sample:f"]
    assert [a.source for a in annotations] == ["parser:kani"] * 2 + ["parser:hax"] + [
        "parser:kani"
    ] * 5 + ["parser:hax"] * 4
    assert annotations[0].guards == ('feature = "verify"', "test", "all(foo, bar)")
    assert annotations[1].guards == ('feature = "verify"', "test")
    assert all(a.guards == ('feature = "verify"',) for a in annotations[2:])
    assert annotations[2].keyword == "requires"
    assert [s.syntax for s in graph.call_sites.values()] == [
        a.description for a in annotations[4:8]
    ]


def test_local_contracts_keep_callable_and_closure_owners_separate(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
#[kani::requires(x > 0)]
fn run(x: u32) {
    let check = |n| test(n);
    #[kani::ensures(|r| *r > 0)]
    fn nested(y: u32) -> u32 { kani::assume(y > 0); y }
    nested(x);
}
""",
    )
    assert set(graph.annotations) == {"sample:run", "sample:run.nested"}
    assert clauses(graph, "sample:run") == [("precondition", None, "#[kani::requires(x > 0)]")]
    assert clauses(graph, "sample:run.nested") == [
        ("postcondition", None, "#[kani::ensures(|r| *r > 0)]"),
        ("assumption", "body", "kani::assume(y > 0)"),
    ]
    assert {s.syntax: s.caller_id for s in graph.call_sites.values() if s.syntax} == {
        "nested(x)": "sample:run",
        "kani::assume(y > 0)": "sample:run.nested",
        "test(n)": "sample:run.$lambda@3_16",
    }


def test_kani_loop_attributes_nested_scopes_and_assertion_context(tmp_path: Path) -> None:
    source = """\
#[kani::panics_if(x > 10)]
#[kani::panics_only_if(x > 5)]
fn target(x: u32) { assert!(x <= 10); }
#[cfg_attr(test, kani::proof_for_contract(target))]
fn check() {
    let mut x: u32 = kani::any();
    #[kani::loop_invariant(x > 0)]
    /* comment between attributes */
    #[kani::loop_modifies(x)]
    #[kani::loop_decreases(x)]
    while x > 1 {
        #[kani::loop_invariant(y > 0)]
        loop { break; }
        x -= 1;
    }
    assert!(x == 1);
    kani::cover(x == 1);
    target(x);
}
fn ordinary() { assert_eq!(1, 1); }
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert set(graph.annotations) == {"sample:target", "sample:check"}
    assert clauses(graph, "sample:target") == [
        ("exceptional_condition", None, "#[kani::panics_if(x > 10)]"),
        ("exceptional_condition", None, "#[kani::panics_only_if(x > 5)]"),
    ]
    assert clauses(graph, "sample:check") == [
        ("invariant", "loop", "#[kani::loop_invariant(x > 0)]"),
        ("frame", "loop", "#[kani::loop_modifies(x)]"),
        ("termination", "loop", "#[kani::loop_decreases(x)]"),
        ("invariant", "loop", "#[kani::loop_invariant(y > 0)]"),
        ("assertion", "body", "assert!(x == 1)"),
    ]
    outer, frame, measure, inner, assertion = graph.annotations["sample:check"]
    assert outer.enclosing_location == frame.enclosing_location == measure.enclosing_location
    assert inner.enclosing_location != outer.enclosing_location
    assert inner.enclosing_location and source_slice(
        source.encode(), inner.enclosing_location
    ).endswith("loop { break; }")
    assert assertion.guards == ("test",)
    assert [s.syntax for s in graph.call_sites.values()] == [
        "kani::any()",
        "kani::cover(x == 1)",
        "target(x)",
    ]


def test_hax_container_context_and_signature_ownership(tmp_path: Path) -> None:
    source = """\
#[hax_lib::attributes]
mod checked {
  struct T { #[refine(value > 0)] value: i32 }
  struct Pair(#[refine(x > 1)] pub i32, i32);
  #[hax_lib::refinement_type(|x| x % 2 == 0)]
  struct Even(u32);
  trait T1 {
     #[requires(self.valid())]
     #[ensures(|r| r > 0)]
     fn get(&self) -> u32;
  }
  impl T {
    #[requires(self.value > 1)]
    #[hax_lib::ensures_ref(|r| *r > 0)]
    #[decreases(self.value)]
    fn run(&self) {}
  }
}
mod normal {
    #[requires(x)] fn f() {}
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert clauses(graph, "sample.checked:T") == [("invariant", "field", "#[refine(value > 0)]")]
    assert clauses(graph, "sample.checked:Pair") == [("invariant", "field", "#[refine(x > 1)]")]
    assert clauses(graph, "sample.checked:Even") == [
        ("invariant", "type", "#[hax_lib::refinement_type(|x| x % 2 == 0)]")
    ]
    key = "sample.checked:T1.get#specification"
    assert graph.nodes[key].kind == NodeKind.SPECIFICATION
    assert dict(graph.nodes[key].attributes)["declaration_only"]
    assert clauses(graph, key) == [
        ("precondition", None, "#[requires(self.valid())]"),
        ("postcondition", None, "#[ensures(|r| r > 0)]"),
    ]
    assert [a.kind.value for a in graph.annotations["sample.checked:T.run"]] == [
        "precondition",
        "postcondition",
        "termination",
    ]
    assert all(
        a.source == "parser:hax"
        for key, items in graph.annotations.items()
        if key.startswith("sample.checked:")
        for a in items
    )
    assert clauses(graph, "sample.normal:f") == [("contract_candidate", None, "#[requires(x)]")]
    assert not graph.call_sites


def test_prusti_contracts_pledges_and_body_macros(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use prusti_contracts::*;
#[invariant(self.x > 0)]
struct S { x: u32 }
#[requires(x > 0)]
#[ensures(result > 0)]
#[terminates]
#[after_expiry(x > 1)]
#[assert_on_expiry(result > 0, x > 1)]
fn run(x: u32) -> u32 {
    while x > 0 {
        body_invariant!(x > 0);
        body_variant!(x);
        prusti_assert!(x >= 0);
        prusti_assume!(valid(x));
        prusti_assert_ne!(x, 0);
    }
    x
}
""",
    )
    assert clauses(graph, "sample:S") == [("invariant", "type", "#[invariant(self.x > 0)]")]
    assert clauses(graph, "sample:run") == [
        ("precondition", None, "#[requires(x > 0)]"),
        ("postcondition", None, "#[ensures(result > 0)]"),
        ("termination", None, "#[terminates]"),
        ("pledge", None, "#[after_expiry(x > 1)]"),
        ("pledge", None, "#[assert_on_expiry(result > 0, x > 1)]"),
        ("invariant", "loop", "body_invariant!(x > 0)"),
        ("termination", "loop", "body_variant!(x)"),
        ("assertion", "body", "prusti_assert!(x >= 0)"),
        ("assumption", "body", "prusti_assume!(valid(x))"),
        ("assertion", "body", "prusti_assert_ne!(x, 0)"),
    ]
    assert {a.source for items in graph.annotations.values() for a in items} == {"parser:prusti"}
    assert not graph.call_sites


@pytest.mark.parametrize("library", ["creusot_std", "creusot_contracts"])
def test_creusot_invariants_and_proofs(tmp_path: Path, library: str) -> None:
    source = """\
use creusot_std::{invariant::Invariant, prelude::*};
struct Count(u32);
impl Invariant for Count {
    #[logic(open)]
    fn invariant(self) -> bool { pearlite! { self.0@ > 0 } }
    fn unrelated(self) -> bool { false }
}
#[requires(x@ > 0)]
#[ensures(result@ == x@)]
#[maintains(valid(x))]
#[variant(x@)]
fn f(x: u32) -> u32 {
    #[invariant(x@ > 0)]
    #[variant(x@)]
    while x > 0 {
        proof_assert!(x@ > 0);
        #[trusted] proof_assert! { valid(x) }
    }
    x
}
fn invariant() -> bool { true }
"""
    graph = parse_clauses(tmp_path / "sample.rs", source.replace("creusot_std", library))
    assert set(graph.annotations) == {"sample:Count", "sample:f"}
    assert clauses(graph, "sample:Count") == [("invariant", "type", "pearlite! { self.0@ > 0 }")]
    assert clauses(graph, "sample:f") == [
        ("precondition", None, "#[requires(x@ > 0)]"),
        ("postcondition", None, "#[ensures(result@ == x@)]"),
        ("invariant", None, "#[maintains(valid(x))]"),
        ("termination", None, "#[variant(x@)]"),
        ("invariant", "loop", "#[invariant(x@ > 0)]"),
        ("termination", "loop", "#[variant(x@)]"),
        ("assertion", "body", "proof_assert!(x@ > 0)"),
        ("assumption", "body", "proof_assert! { valid(x) }"),
    ]
    assert {a.source for items in graph.annotations.values() for a in items} == {"parser:creusot"}


def test_body_guards_include_conditional_trust_and_nested_blocks(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use creusot_std::prelude::*;
#[cfg(test)]
fn demo() {
    #[cfg_attr(foo, trusted)]
    proof_assert! { valid(x) }
    #[cfg(bar)] { kani::assume(true); }
    #[cfg(any(foo,bar))] if test() { kani::assume(false); }
    proof_assert!(x == 0);
}
""",
    )
    assert [(a.kind.value, a.guards) for a in graph.annotations["sample:demo"]] == [
        ("assumption", ("test", "foo")),
        ("assumption", ("test", "bar")),
        ("assumption", ("test", "any(foo,bar)")),
        ("assertion", ("test",)),
    ]


def test_anodized_keeps_fields_with_nested_commas_and_capture_context(tmp_path: Path) -> None:
    source = """\
use anodized::spec as check;
#[check(requires: [x > 0, p(x,y)], maintains: x > 0, captures: old = x,
        #[cfg(feature="check")] ensures: |r: u32, prev: u32| [q(r,old), r > prev],)]
fn foo(x:u32) {
    #[check(maintains: x >= 0, decreases: distance::<Start, End>(x))]
    for n in 0..x { }
}
#[anodized::spec(maintains: self.x > 0)]
struct Positive { x: u32 }
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert clauses(graph, "sample:foo") == [
        ("precondition", None, "requires: [x > 0, p(x,y)]"),
        ("invariant", None, "maintains: x > 0"),
        ("postcondition", None, "ensures: |r: u32, prev: u32| [q(r,old), r > prev]"),
        ("invariant", "loop", "maintains: x >= 0"),
        ("termination", "loop", "decreases: distance::<Start, End>(x)"),
    ]
    assert clauses(graph, "sample:Positive") == [("invariant", "type", "maintains: self.x > 0")]
    post = graph.annotations["sample:foo"][2]
    assert post.guards == ('feature="check"',)
    assert post.enclosing_location and "captures: old = x" in source_slice(
        source.encode(), post.enclosing_location
    )
    assert {a.source for items in graph.annotations.values() for a in items} == {"parser:anodized"}


def test_hacspec_boundaries_and_assertions(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use hacspec_attributes::hacspec_unsafe;
use hacspec_lib::prelude::*;
#[hacspec_unsafe(outside)]
fn outside() {}
#[hacspec_unsafe]
fn compare(a: &[u8], b: &[u8]) {
    assert_bytes_eq!(a, b);
    assert_secret_array_eq!(a, b);
    hacspec_lib::assert_secret_seq_eq!(a, b);
    assert!(a == b);
}
""",
    )
    assert clauses(graph, "sample:outside") == [
        ("verification_boundary", None, "#[hacspec_unsafe(outside)]")
    ]
    assert clauses(graph, "sample:compare") == [
        ("verification_boundary", None, "#[hacspec_unsafe]"),
        ("assertion", "body", "assert_bytes_eq!(a, b)"),
        ("assertion", "body", "assert_secret_array_eq!(a, b)"),
        ("assertion", "body", "hacspec_lib::assert_secret_seq_eq!(a, b)"),
    ]
    assert all(a.source == "parser:hacspec_rust" for v in graph.annotations.values() for a in v)


def test_kani_calls_use_only_the_visible_pattern_bindings(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use kani::assume;
type F = fn(bool);
struct Slot { assume: F }
struct Callback { f: F }
fn run(items: Vec<F>, value: Option<F>, flag: bool, slot: Slot, callback: Callback) {
    for assume in { assume(!items.is_empty()); items } { assume(false); }
    assume(flag);
    match value {
        Some(assume) if flag => { assume(false); }
        _ => { assume(!flag); }
    }
    if let Some(assume) = { assume(ready()); value } {
        assume(false);
    } else {
        assume(value.is_none());
    }
    while let Some(assume) = value { assume(false); break; }
    if let Some(assume) = value && { assume(false); flag } { assume(false); }
    if let Some(r#assume) = value { assume(false); }
    if let Slot { assume: other } = slot { assume(value.is_some()); }
    if let Slot { assume } = slot { assume(false); }
    if let Callback { f: assume } = callback { assume(false); }
    assume(true);
    let r#assume = |_| {};
    assume(false);
}
fn outer(assume: F) { fn inner() { assume(true); } assume(false); }
fn items() {
    const C: () = { assume(false); };
    static S: () = { assume(false); };
}
""",
    )
    assert set(graph.annotations) == {"sample:run", "sample:outer.inner"}
    assert [a.description for a in graph.annotations["sample:run"]] == [
        "assume(!items.is_empty())",
        "assume(flag)",
        "assume(!flag)",
        "assume(ready())",
        "assume(value.is_none())",
        "assume(value.is_some())",
        "assume(true)",
    ]
    assert clauses(graph, "sample:outer.inner") == [("assumption", "body", "assume(true)")]


def test_ambiguous_imports_local_shadowing_and_calls(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use other::requires;
use hax_lib::ensures as ok;
use prusti_contracts::ensures as ok;
#[requires(false)]
#[ok(true)]
fn f() {}
#[cfg(feature="verify")] use prusti_contracts::requires as pre;
#[pre(true)] fn conditional() {}
mod hidden {
    mod kani { pub fn assume(_: bool) {} }
    #[kani::requires(false)]
    fn test() { kani::assume(false); assert!(false); }
}
mod unresolved {
    #[requires(x > 0)]
    fn check(x: i32) {
        assume(x>0);
        assert!(x>0);
        requires(x>0);
        other::proof_assert!(x>0);
    }
}
mod known {
    use kani::assume;
    fn f() {
        assume(true);
        let assume = |_| {};
        assume(false);
    }
    fn g(assume: fn(bool)) { assume(false); }
}

""",
    )
    assert set(graph.annotations) == {
        "sample:f",
        "sample:conditional",
        "sample.unresolved:check",
        "sample.known:f",
    }
    assert clauses(graph, "sample.known:f") == [("assumption", "body", "assume(true)")]
    for key, possible in [
        ("sample:f", AnnotationKind.POSTCONDITION),
        ("sample:conditional", AnnotationKind.PRECONDITION),
        ("sample.unresolved:check", AnnotationKind.PRECONDITION),
    ]:
        (candidate,) = graph.annotations[key]
        assert candidate.kind == AnnotationKind.CONTRACT_CANDIDATE
        assert candidate.confidence == "uncertain" and candidate.source == "parser:rust"
        assert candidate.possible_kind == possible
    engine = QueryEngine.from_graph(graph)
    assert engine.nodes_with_annotation(AnnotationKind.PRECONDITION) == []
    assert engine.nodes_with_annotation(AnnotationKind.POSTCONDITION) == []
    # The closure also has an implicit deferred edge with no call expression.
    assert [s.syntax for s in graph.call_sites.values() if s.syntax] == [
        "kani::assume(false)",
        "assume(x>0)",
        "requires(x>0)",
        "assume(true)",
        "assume(false)",
        "assume(false)",
    ]


def test_rust_filters_misplaced_and_empty_markers(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use prusti_contracts::*;
#[requires(/* no predicate */)]
#[ensures()]
#[kani::loop_invariant(x)]
fn empty() {
    let _ = "#[kani::requires(false)]";
    // kani::assume(false);
    body_invariant!(false);
    opaque! { #[requires(false)] fn nope() {} }
    let _nested = || { prusti_assert!(false); };
    assert!(true);
}
#[other::ensures(false)] fn other() {}
#[kani::requires(true)] const C: u32 = 0;
fn next() {}
#[requires(x)] struct S;
trait NoContract { fn missing(); }
""",
    )
    (closure,) = graph.annotations
    assert closure.startswith("sample:empty.$lambda@")
    assert clauses(graph, closure) == [("assertion", "body", "prusti_assert!(false)")]
    assert not any(u.kind == NodeKind.SPECIFICATION for u in graph.nodes.values())


def test_bodyless_rust_clauses_never_supply_an_executable_target(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
#[cfg(unix)]
extern "C" {
    #[kani::requires(x > 0)]
    fn external(x: u32) -> u32;
    fn unmarked();
}
#[requires(x > 0)] fn check(x: u32);
fn run() { external(1); check(1); }
macro_rules! emit { () => { #[kani::requires(true)] fn generated() {} } }
""",
    )
    assert set(graph.annotations) == {"sample:external#specification", "sample:check#specification"}
    assert graph.annotations["sample:external#specification"][0].guards == ("unix",)
    assert (
        graph.annotations["sample:check#specification"][0].kind == AnnotationKind.CONTRACT_CANDIDATE
    )
    assert not any(
        edge.target_id in graph.annotations and edge.source_id == "sample:run"
        for edge in graph.edges
    )
    assert {s.syntax for s in graph.call_sites.values() if s.syntax} == {"external(1)", "check(1)"}


def test_alias_chains_conflicting_preludes_and_unrelated_paths(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
extern crate prusti_contracts as pc;
use pc::requires as pre;
use kani::assume as _;

#[pc::requires(a > 0)]
fn direct(a: u32) { assume!(a > 0); }
#[pre(b > 0)]
fn aliased(b: u32) {}
#[cfg_attr(test, hax_lib::attributes)]
impl Example {
    #[requires(true)] fn m() {}
}
#[allow(dead_code)] struct Other { #[refine(x > 0)] x: u32 }
#[kani::requires = "foo"] fn value() {}
#[kani::unrelated::requires(x)] fn nested() {}
#[cfg_attr(test, kani requires(x))] fn malformed() {}
#[cfg_attr(test, kani::requires::(x))] fn trailing_separator() {}
#[prusti_contracts::trusted = "not a marker"] fn assigned_marker() {}
mod shadow {
    union kani { x: f32, y: u32 }
    #[kani::requires(true)] fn local() {}
}
mod inner {
    use prusti_contracts::*;
    use something::*;
    #[requires(1>0)] fn f() {}
}
mod named {
    fn assume(_: bool) {}
    macro_rules! prusti_assert { ($e:expr) => {}; }
    use prusti_contracts::*;
    fn f() { prusti_assert!(false); assume(false); }
}
mod child {
    use super::pc;
    #[pc::ensures(true)] fn ok() {}
}
mod hidden_crate {
    mod kani {}
    use kani::requires;
    #[requires(wrong)] fn skip() {}
}
mod name_conflict {
    use kani::*;
    fn assume(x: bool) {}
    fn test() { assume(true); }
}
""",
    )
    assert {
        key: [(a.source, a.description) for a in items] for key, items in graph.annotations.items()
    } == {
        "sample:direct": [("parser:prusti", "#[pc::requires(a > 0)]")],
        "sample:aliased": [("parser:prusti", "#[pre(b > 0)]")],
        "sample:Example.m": [("parser:rust", "#[requires(true)]")],
        "sample:Other": [("parser:rust", "#[refine(x > 0)]")],
        "sample.inner:f": [("parser:rust", "#[requires(1>0)]")],
        "sample.child:ok": [("parser:prusti", "#[pc::ensures(true)]")],
    }


def test_attribute_imports_are_independent_of_trait_method_names(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
use prusti_contracts::{self, *};
trait T {
    fn requires();
    #[requires(true)]
    #[cfg_attr(test, ::kani::ensures(true),)]
    fn demo();
}
""",
    )
    assert [
        (a.source, a.description, a.guards)
        for a in graph.annotations["sample:T.demo#specification"]
    ] == [
        ("parser:prusti", "#[requires(true)]", ()),
        ("parser:kani", "::kani::ensures(true)", ("test",)),
    ]


def test_super_import_inside_function_skips_blocks_and_child_alias(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
extern crate prusti_contracts as pc;
mod child {
    use hax_lib as pc;
    #[super::pc::requires(true)] fn direct() {}
    fn f() {
        use super::pc;
        #[pc::requires(x > 0)] fn g(x: u32) {}
    }
    mod grandchild {
        fn f() {
            { use super::super::pc as spec; #[spec::ensures(true)] fn h() {} }
        }
    }
}
fn root() {
    use super::pc as missing;
    #[missing::requires(false)] fn unbound() {}
}
""",
    )
    assert {owner: [a.source for a in items] for owner, items in graph.annotations.items()} == {
        "sample.child:direct": ["parser:prusti"],
        "sample.child:f.g": ["parser:prusti"],
        "sample.child.grandchild:f.h": ["parser:prusti"],
    }


def test_cyclic_import_aliases_stop_before_later_contract(tmp_path: Path) -> None:
    path = tmp_path / "sample.rs"
    path.write_text("""\
use a as b;
use b as a;
#[a::requires(true)] fn unbound() {}
#[kani::requires(false)] fn known() {}
""")
    graph, _ = parse_work(path, max_work=100_000)
    assert not graph.parse_diagnostics
    assert set(graph.annotations) == {"sample:known"}
    assert clauses(graph, "sample:known") == [("precondition", None, "#[kani::requires(false)]")]


def test_invalid_utf8_emits_framework_specific_diagnostic(tmp_path: Path) -> None:
    path = tmp_path / "sample.rs"
    path.write_bytes(b"#[kani::requires(/*\xff*/ true)]\nfn f(){}")
    graph = parse_file(str(path))
    assert not graph.annotations
    (diagnostic,) = graph.parse_diagnostics
    assert diagnostic.language == "rust" and diagnostic.grammar == "kani"
    assert diagnostic.kind == "unsupported"
    assert diagnostic.message == "Invalid UTF-8 in verification clause"


def test_malformed_rust_metadata_and_clean_siblings(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
#[kani::requires(true)]
fn bad_header(x: ) {}
#[kani::ensures(true)]
fn good_header(x: u32) { ??? }
fn body() { kani::assume(,); kani::check(); hax_lib::assert!(); }
#[anodized::spec(requires:, ensures:)]
fn empty() {}
#[anodized::spec(requires: true, #[cfg(foo)] ensures:)]
fn good() {}
#[anodized::spec(requires: true, #[cfg(foo)])]
#[anodized::spec(ensures: true, #)]
#[anodized::spec(requires: x == y, ensures)]
#[anodized::spec(#[] maintains: false)]
fn truncated() {}
#[creusot_std::invariant(true)]
struct Wrong {}
#[anodized::spec(ensures: false)]
struct InvalidField;
fn wrong_loop() {
    #[prusti_contracts::invariant(true)]
    #[anodized::spec(requires: false)]
    while false {}
}
#[kani::requires(,)] fn no_predicate() {}
#[spec(maintains:)] struct Missing;
#[spec(ensures: )] fn no_return() {}
#[cfg_attr(test, kani:::requires(x))] fn not_a_path() {}
""",
        strict=False,
    )
    assert graph.parse_diagnostics
    assert set(graph.annotations) == {"sample:good", "sample:good_header", "sample:truncated"}
    assert clauses(graph, "sample:truncated") == [
        ("precondition", None, "requires: true"),
        ("postcondition", None, "ensures: true"),
        ("precondition", None, "requires: x == y"),
    ]
    assert clauses(graph, "sample:good_header") == [
        ("postcondition", None, "#[kani::ensures(true)]")
    ]
    assert clauses(graph, "sample:good") == [("precondition", None, "requires: true")]


@pytest.mark.parametrize(
    "library,attr,source",
    [
        ("kani", "requires(x > 0)", "kani"),
        ("hax_lib", "requires(x > 0)", "hax"),
        ("prusti_contracts", "requires(x > 0)", "prusti"),
        ("creusot_std", "requires(x > 0)", "creusot"),
        ("hacspec_attributes", "hacspec_unsafe(outside)", "hacspec_rust"),
        ("anodized", "spec(requires: x > 0)", "anodized"),
    ],
)
def test_relative_framework_paths(tmp_path: Path, library: str, attr: str, source: str) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        f"""\
use {library} as k;
mod proof {{
    use crate::k;
    #[k::{attr}] fn imported(x: u32) {{}}
    #[self::k::{attr}] fn relative(x: u32) {{}}
    #[crate::k::{attr}] fn root(x: u32) {{}}
    fn f() {{
        use other as k;
        #[self::k::{attr}] fn nested(x: u32) {{}}
        #[k::{attr}] fn hidden(x: u32) {{}}
    }}
}}
""",
    )
    assert {owner: [a.source for a in rows] for owner, rows in graph.annotations.items()} == {
        f"lib.proof:{name}": [f"parser:{source}"]
        for name in ("imported", "relative", "root", "f.nested")
    }


def test_conditional_framework_aliases_stay_candidates(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        """\
#[cfg(test)] use kani as k;
#[cfg(not(test))] use prusti_contracts as k;
use k::requires as pre;
#[pre(true)] fn one() {}
#[k::requires(true)] fn two() {}
mod child {
    use crate::k::requires;
    #[requires(true)] fn three() {}
}
#[cfg(test)] use unrelated as u;
#[u::requires(true)] fn ignored() {}
""",
    )
    assert set(graph.annotations) == {"lib:one", "lib:two", "lib.child:three"}
    for rows in graph.annotations.values():
        (a,) = rows
        assert a.kind == AnnotationKind.CONTRACT_CANDIDATE
        assert a.possible_kind == AnnotationKind.PRECONDITION
        assert a.confidence == "uncertain"
    assert not QueryEngine.from_graph(graph).nodes_with_annotation(AnnotationKind.PRECONDITION)


def test_rust_raw_module_macro_and_import_names(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        """\
mod r#kani { pub fn assume(_: bool) {} }
fn local() { kani::assume(true); }
use ::kani::assume;
fn external() { assume(true); }
mod tests {
    use super::*;
    fn hidden() { kani::assume(true); }
}
#[crate::kani::requires(true)] fn local_attr() {}
mod inner {
    use r#kani::requires as r#pre;
    #[r#pre(true)] fn check() {}
    macro_rules! r#assert { ($p:expr) => {}; }
    #[kani::proof] fn harness() { assert!(false); }
}
""",
    )
    assert set(graph.annotations) == {"lib.inner:check", "lib:external"}
    assert clauses(graph, "lib.inner:check") == [("precondition", None, "#[r#pre(true)]")]
    assert clauses(graph, "lib:external") == [("assumption", "body", "assume(true)")]


def test_closures_own_body_clauses_without_losing_outer_bindings(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        """\
use kani::assume;
#[cfg(test)]
#[kani::proof]
fn run() {
    let check = |x: u32| {
        kani::assume(x > 0);
        kani::assert(x > 0, "ok");
        assert!(x > 0);
        #[kani::loop_invariant(x > 0)]
        while x > 0 { break; }
    };
    let nested = || || kani::check(true, "nested");
    let shadowed = |assume| assume(false);
    let assume = |_| {};
    let captures = || assume(false);
}
""",
    )
    check, nested = sorted(graph.annotations, key=lambda k: graph.nodes[k].location.start_line)
    assert check.startswith("lib:run.$lambda@5_")
    assert nested.startswith("lib:run.$lambda@12_") and nested.count("$lambda") == 2
    assert clauses(graph, check) == [
        ("assumption", "body", "kani::assume(x > 0)"),
        ("assertion", "body", 'kani::assert(x > 0, "ok")'),
        ("assertion", "body", "assert!(x > 0)"),
        ("invariant", "loop", "#[kani::loop_invariant(x > 0)]"),
    ]
    assert clauses(graph, nested) == [("assertion", "body", 'kani::check(true, "nested")')]
    assert all(a.guards == ("test",) for rows in graph.annotations.values() for a in rows)
    assert [s.syntax for s in graph.call_sites.values() if s.caller_id == check and s.syntax] == [
        "kani::assume(x > 0)",
        'kani::assert(x > 0, "ok")',
    ]


def test_relative_imports_across_blocks_and_inline_modules(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        """\
use kani as k;
#[cfg_attr(test, self::k::requires(true))]
fn outer() {
    use k::requires as pre;
    #[pre(true)] fn nested() {}
}
mod proof {
    pub use prusti_contracts as p;
    pub use hax_lib::requires as contract;
    mod tests {
        use super::*;
        #[p::requires(true)] fn glob() {}
        #[contract(true)] fn inherited() {}
    }
}
mod other {
    use crate::proof::{p, contract};
    #[p::requires(true)] fn grouped() {}
    #[contract(true)] fn direct() {}
    #[crate::proof::p::ensures(true)] fn absolute() {}
}
mod local {
    pub mod kani {
        pub fn assume(_: bool) {}
    }
    fn call() { self::kani::assume(false); }
}
""",
    )
    assert {owner: [a.source for a in rows] for owner, rows in graph.annotations.items()} == {
        "lib:outer": ["parser:kani"],
        "lib:outer.nested": ["parser:kani"],
        "lib.proof.tests:glob": ["parser:prusti"],
        "lib.proof.tests:inherited": ["parser:hax"],
        "lib.other:grouped": ["parser:prusti"],
        "lib.other:direct": ["parser:hax"],
        "lib.other:absolute": ["parser:prusti"],
    }
    assert graph.annotations["lib:outer"][0].guards == ("test",)


def test_relative_globs_do_not_confirm_conditional_or_competing_imports(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        """\
use prusti_contracts as pc;
mod gated {
    #[cfg(test)] use super::*;
    #[pc::requires(true)] fn f() {}
}
mod mixed {
    use super::*;
    use other::*;
    #[pc::requires(true)] fn g() {}
}
mod unknown {
    use crate::missing::*;
    use kani::*;
    #[requires(true)] fn h() {}
}
mod prelude { pub use hax_lib as h; }
#[prelude::h::requires(true)] fn known() {}
#[prelude::kani::requires(false)] fn absent() {}
#[cfg(proof)] mod hooks { pub use kani as k; }
#[hooks::k::requires(true)] fn conditional() {}
use prelude::*;
#[h::requires(true)] fn imported() {}
""",
    )
    assert {n: [a.kind.value for a in rows] for n, rows in graph.annotations.items()} == {
        "lib.gated:f": ["contract_candidate"],
        "lib.mixed:g": ["contract_candidate"],
        "lib.unknown:h": ["contract_candidate"],
        "lib:known": ["precondition"],
        "lib:conditional": ["contract_candidate"],
        "lib:imported": ["precondition"],
    }


def test_malformed_kani_call_does_not_obscure_a_later_clause(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "lib.rs",
        'fn f() { kani::assume(x + ); kani::assert(true, "ok"); }',
        strict=False,
    )
    assert graph.parse_diagnostics
    assert clauses(graph, "lib:f") == [("assertion", "body", 'kani::assert(true, "ok")')]


def test_conditional_calls_need_import_evidence(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
#[cfg(test)] use kani as k;
#[cfg(not(test))] use other as k;
use k::assume as presume;
#[cfg(test)] use hax_lib::{assert, assume};
#[kani::proof]
fn proof() {
    presume(true);
    k::check(true, "check");
    assume!(true);
    assert!(true);
    let presume = |x| x;
    presume(false);
}
mod plain {
    fn ordinary() { check(false); assert!(false); assume!(false); }
}
""",
    )
    assert set(graph.annotations) == {"sample:proof"}
    rows = graph.annotations["sample:proof"]
    assert [(a.description, a.possible_kind) for a in rows] == [
        ("presume(true)", AnnotationKind.ASSUMPTION),
        ('k::check(true, "check")', AnnotationKind.ASSERTION),
        ("assume!(true)", AnnotationKind.ASSUMPTION),
        ("assert!(true)", AnnotationKind.ASSERTION),
    ]
    assert all(
        a.kind == AnnotationKind.CONTRACT_CANDIDATE and a.confidence == "uncertain" for a in rows
    )
    engine = QueryEngine.from_graph(graph)
    assert not engine.nodes_with_annotation(AnnotationKind.ASSUMPTION)
    assert not engine.nodes_with_annotation(AnnotationKind.ASSERTION)


def test_extern_crate_bypasses_local_names_and_unrelated_globs(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
mod r#kani { pub fn assume(_: bool) {} }
extern crate kani as real;
fn f() { real::assume(true); kani::assume(false); }
mod other;
mod inner {
    use super::other::*;
    fn test() { kani::assume(true); }
}
""",
    )
    assert set(graph.annotations) == {"sample:f", "sample.inner:test"}
    assert clauses(graph, "sample:f") == [("assumption", "body", "real::assume(true)")]
    assert clauses(graph, "sample.inner:test") == [("assumption", "body", "kani::assume(true)")]


def test_kani_harness_does_not_confirm_unresolved_proof_macros(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
fn plain() { proof_assert!(ok()); assert!(false); }
#[kani::proof]
fn harness() { proof_assert!(ok()); assert!(true); }
""",
    )
    candidate = ("contract_candidate", "body", "proof_assert!(ok())")
    assert clauses(graph, "sample:plain") == [candidate]
    assert clauses(graph, "sample:harness") == [candidate, ("assertion", "body", "assert!(true)")]
    for rows in graph.annotations.values():
        assert rows[0].possible_kind == AnnotationKind.ASSERTION
        assert rows[0].confidence == "uncertain"
