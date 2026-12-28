"""Function, loop, proof and type clauses from the five verification frontends."""

from pathlib import Path

import pytest

from tests.contract_helpers import clauses, parse_clauses, source_slice
from trailmark.models import EdgeKind, NodeKind

pytestmark = pytest.mark.mutation_fast


def test_dafny_refinements_frames_and_statement_expressions(tmp_path: Path) -> None:
    source = """\
type Pos = x: int | x > 0 witness 1
newtype NonNeg = n: int | n >= 0
predicate Ok(x: int) { x >= 0 }
function Inc(x: int): int { x + 1 }
function Test(x: int): int
  reads {}
  decreases x
{ assert Ok(x); Inc(x) }
method Placeholder() { assert ...; assume ...; }
method Run(a: array<int>, n: int)
    requires n > 0
    modifies a
    ensures Ok(n)
    decreases n
{
    var i := 0;
    while i < n
        invariant Ok(i)
        decreases n - i
        modifies a
    {
        /* π */ assert Ok(i);
        assume Ok(i);
        i := Inc(i);
    }
}
"""
    graph = parse_clauses(tmp_path / "Demo.dfy", source)
    assert "Demo:Placeholder" not in graph.annotations
    assert clauses(graph, "Demo:Pos") == [("invariant", "type", "x > 0")]
    assert clauses(graph, "Demo:NonNeg") == [("invariant", "type", "n >= 0")]
    assert clauses(graph, "Demo:Test") == [
        ("frame", None, "reads {}"),
        ("termination", None, "decreases x"),
        ("assertion", "body", "assert Ok(x);"),
    ]
    assert clauses(graph, "Demo:Run") == [
        ("precondition", None, "requires n > 0"),
        ("frame", None, "modifies a"),
        ("postcondition", None, "ensures Ok(n)"),
        ("termination", None, "decreases n"),
        ("invariant", "loop", "invariant Ok(i)"),
        ("termination", "loop", "decreases n - i"),
        ("frame", "loop", "modifies a"),
        ("assertion", "body", "assert Ok(i);"),
        ("assumption", "body", "assume Ok(i);"),
    ]
    assert [s.syntax for s in graph.call_sites.values()] == ["Inc(x)", "Inc(i)"]


def test_dafny_inferred_newtype_binder_shadows_global(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "Demo.dfy",
        """\
const x: int := 3
predicate P(t: int) { t >= 0 }
newtype T = x | P(x) witness 0
newtype U = n: int | P(x)
""",
    )
    assert clauses(graph, "Demo:T") == [("invariant", "type", "P(x)")]
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.REFERENCES] == [
        ("Demo:T", "Demo:P"),
        ("Demo:U", "Demo:P"),
        ("Demo:U", "Demo:x"),
    ]


def test_fstar_implicit_refinements_and_initializer_proofs(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "Ref.fst",
        """\
module Ref
val safe : #x:int{x > 0} -> Tot (v:int{v > 0})
let _ = assert True
""",
    )
    assert clauses(graph, "Ref:Ref.safe") == [
        ("precondition", "parameter", "x:int{x > 0}"),
        ("postcondition", "result", "v:int{v > 0}"),
    ]
    assert clauses(graph, "Ref:Ref.<initializer>@3") == [("assertion", "body", "assert True")]


def test_fstar_named_assumptions_and_assumed_signatures(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "Ref.fst",
        """\
module Ref
val positive : int -> bool
assume A : positive 1
assume val trusted : x:int -> Lemma (requires (x > 0)) (ensures (positive x))
""",
    )
    assert graph.nodes["Ref:Ref.A"].kind == NodeKind.SPECIFICATION
    assert clauses(graph, "Ref:Ref.A") == [("assumption", None, "assume A : positive 1")]
    assert clauses(graph, "Ref:Ref.trusted") == [
        (
            "assumption",
            None,
            "assume val trusted : x:int -> Lemma (requires (x > 0)) (ensures (positive x))",
        ),
        ("precondition", None, "requires (x > 0)"),
        ("postcondition", None, "ensures (positive x)"),
    ]
    assert any(
        edge.source_id == "Ref:Ref.A"
        and edge.target_id == "Ref:Ref.positive"
        and edge.kind == EdgeKind.REFERENCES
        for edge in graph.edges
    )
    assert not graph.call_sites


def test_fstar_uses_direct_refinements_and_stops_at_nested_functions(tmp_path: Path) -> None:
    source = """\
module Ref
type pos = x:int{x>0}
type recd = { v: x:int{x>0} }
val pick_spec: x:int{x > 0} -> f:(int -> y:int{y > 0}) -> Tot (z:int{z > x}) (decreases x)
let pick (x:int{x > 0}) (f:int -> int) : Pure (y:int{y>=x})
  (requires (x>1)) (ensures (fun r -> r > 1)) =
  assert (x>0); let local y = assert false; y in
  let _ = assume (x<10) in f x
val other: f:(x:int{x<0} -> Tot (n:int{n>0})) -> Tot int
let wrapper x = fun y -> assert True; y
"""
    graph = parse_clauses(tmp_path / "Ref.fst", source)
    assert set(graph.annotations) == {
        "Ref:Ref.pos",
        "Ref:Ref.recd",
        "Ref:Ref.pick_spec",
        "Ref:Ref.pick",
    }
    assert clauses(graph, "Ref:Ref.pos") == [("invariant", "type", "x:int{x>0}")]
    assert clauses(graph, "Ref:Ref.recd") == [("invariant", "field", "x:int{x>0}")]
    assert clauses(graph, "Ref:Ref.pick_spec") == [
        ("precondition", "parameter", "x:int{x > 0}"),
        ("postcondition", "result", "z:int{z > x}"),
        ("termination", None, "decreases x"),
    ]
    assert clauses(graph, "Ref:Ref.pick") == [
        ("precondition", "parameter", "(x:int{x > 0})"),
        ("postcondition", "result", "y:int{y>=x}"),
        ("precondition", None, "requires (x>1)"),
        ("postcondition", None, "ensures (fun r -> r > 1)"),
        ("assertion", "body", "assert (x>0)"),
        ("assumption", "body", "assume (x<10)"),
    ]


def test_whyml_local_function_proofs_do_not_hide_the_continuation(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "M.mlw",
        """\
module M
let f () =
  let helper () = assert { false } in
  let other x = assume { x = 0 } in
  check { true }
end
""",
    )
    assert clauses(graph, "M:M.f") == [("assertion", "body", "check { true }")]


def test_whyml_named_specs_multiple_patterns_exception_lists_and_empty_effects(
    tmp_path: Path,
) -> None:
    source = """\
module M
type t = {mutable v:int} invariant pos { v > 0 }
let y () = 1
val foo (x:t) : int
  requires named { x.v > 0 }
  ensures OK { result >= 0 }
  raises { Empty, M.Bad }
  raises { | Empty -> x.v = 0 | M.Bad n -> n = x.v }
  returns { Some y -> y = x.v | None -> true }
  reads {} writes { x.v, y } alias { a with b, c with result }
  variant v1 { x.v with rel, 0 }
  alias {} writes {} diverges
let f () = while true do invariant inv { true } variant { x }
    assert { true }; check { true }; assume { true } done
end
"""
    graph = parse_clauses(tmp_path / "M.mlw", source)
    assert clauses(graph, "M:M.t") == [("invariant", "type", "invariant pos { v > 0 }")]
    assert clauses(graph, "M:M.foo") == [
        ("precondition", None, "requires named { x.v > 0 }"),
        ("postcondition", None, "ensures OK { result >= 0 }"),
        ("exceptional_condition", None, "raises { Empty, M.Bad }"),
        ("postcondition", None, "raises { | Empty -> x.v = 0 | M.Bad n -> n = x.v }"),
        ("postcondition", None, "returns { Some y -> y = x.v | None -> true }"),
        ("frame", None, "reads {}"),
        ("frame", None, "writes { x.v, y }"),
        ("frame", None, "alias { a with b, c with result }"),
        ("termination", None, "variant v1 { x.v with rel, 0 }"),
        ("frame", None, "alias {}"),
        ("frame", None, "writes {}"),
        ("termination", None, "diverges"),
    ]
    assert clauses(graph, "M:M.f") == [
        ("invariant", "loop", "invariant inv { true }"),
        ("termination", "loop", "variant { x }"),
        ("assertion", "body", "assert { true }"),
        ("assertion", "body", "check { true }"),
        ("assumption", "body", "assume { true }"),
    ]
    # The binding y is local to the first arm. The separate writes list still sees M.y.
    assert [
        e.location.start_line
        for e in graph.edges
        if e.source_id == "M:M.foo" and e.target_id == "M:M.y" and e.location
    ] == [10]


def test_whyml_pattern_names_are_local_to_a_single_alternative(tmp_path: Path) -> None:
    source = """\
module M
let y () = 1
val foo (x:int) : int
  returns { Some y -> y = x | None -> y () > 0 }
  raises { | Bad y -> y = x | Empty -> y () > 0 }
end
"""
    graph = parse_clauses(tmp_path / "M.mlw", source)
    uses = [
        e.location
        for e in graph.edges
        if e.source_id == "M:M.foo" and e.target_id == "M:M.y" and e.location
    ]
    assert [(loc.start_line, loc.start_col) for loc in uses] == [
        (i, source.splitlines()[i - 1].index("y ()")) for i in (4, 5)
    ]


def test_move_merges_inline_and_named_clauses_on_one_line(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.move",
        "module std::test { spec run { ensures true; } fun run() { spec { assert true; }; } "
        "spec run { aborts_if false; } }",
    )
    assert clauses(graph, "sample:std::test:run") == [
        ("postcondition", None, "ensures true;"),
        ("assertion", "body", "assert true;"),
        ("exceptional_condition", None, "aborts_if false;"),
    ]


def test_move_keeps_module_struct_and_inline_obligations_separate(tmp_path: Path) -> None:
    source = """\
module std::test {
    struct T { v: u64 }
    spec module { invariant global_ok(); }
    spec T { invariant v > 0; }
    fun run(x: u64) {
        let callback = |y| { spec { assume y > 0; }; y };
        spec { assume ok(x); decreases x; };
        while (x > 1) {
            spec { invariant positive(x); decreases x; assert ok(x); };
            body(x);
        };
    }
    spec run { aborts_with 1, 2; succeeds_if x == 1; modifies global<T>(a); invariant ok(x); }
}
"""
    graph = parse_clauses(tmp_path / "sample.move", source)
    assert clauses(graph, "sample:std::test") == [("invariant", "module", "invariant global_ok();")]
    assert clauses(graph, "sample:std::test:T") == [("invariant", "type", "invariant v > 0;")]
    assert clauses(graph, "sample:std::test:run") == [
        ("assumption", "body", "assume ok(x);"),
        ("termination", "body", "decreases x;"),
        ("invariant", "loop", "invariant positive(x);"),
        ("termination", "loop", "decreases x;"),
        ("assertion", "body", "assert ok(x);"),
        ("exceptional_condition", None, "aborts_with 1, 2;"),
        ("exceptional_condition", None, "succeeds_if x == 1;"),
        ("frame", None, "modifies global<T>(a);"),
        ("invariant", None, "invariant ok(x);"),
    ]
    assert [s.syntax for s in graph.call_sites.values()] == ["body(x)"]


def test_verus_loop_proof_operands_are_erased_and_call_in_body_is_preserved(tmp_path: Path) -> None:
    source = """\
verus! {
    fn spec_help(x: int) -> bool { true }
    fn body() {}
    fn run(x: int) -> (r:int)
        requires x > 0,
        ensures r >= 0,
        returns x,
        recommends spec_help(x),
        decreases x,
        opens_invariants none
        no_unwind
    {
        while x != 0
          invariant spec_help(x),
          invariant_except_break x > 0,
          invariant_ensures x >= 0,
          ensures x == 0,
          decreases x,
        {
            assert(spec_help(x)) by { assume(spec_help(x)); }
            body();
        }
        proof { assert(spec_help(x)); }
        assume(spec_help(x));
        x
    }
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert set(graph.annotations) == {"sample:run"}
    assert clauses(graph, "sample:run") == [
        ("precondition", None, "requires x > 0,"),
        ("postcondition", None, "ensures r >= 0,"),
        ("postcondition", None, "returns x,"),
        ("recommendation", None, "recommends spec_help(x),"),
        ("termination", None, "decreases x,"),
        ("frame", None, "opens_invariants none"),
        ("exceptional_condition", None, "no_unwind"),
        ("invariant", "loop", "invariant spec_help(x),"),
        ("invariant", "loop", "invariant_except_break x > 0,"),
        ("invariant", "loop", "invariant_ensures x >= 0,"),
        ("postcondition", "loop", "ensures x == 0,"),
        ("termination", "loop", "decreases x,"),
        ("assertion", "body", "assert(spec_help(x)) by { assume(spec_help(x)); }"),
        ("assumption", "body", "assume(spec_help(x))"),
        ("assertion", "body", "assert(spec_help(x))"),
        ("assumption", "body", "assume(spec_help(x))"),
    ]
    enclosing = graph.annotations["sample:run"][7].enclosing_location
    assert enclosing and source_slice(source.encode(), enclosing).startswith("while x != 0")
    assert [edge.target_id for edge in graph.edges if edge.kind == EdgeKind.CALLS] == [
        "sample:body"
    ]
    assert len(graph.call_sites) == 1


def test_verus_links_proof_dependencies_without_runtime_calls(tmp_path: Path) -> None:
    source = """\
mod facts { verus! { pub proof fn lemma<T>(x: T) {} } }
use facts::lemma as prove;
verus! {
    spec fn positive(x: int) -> bool { x > 0 }
    fn step() {}
    fn run(x: int) requires positive(x), {
        proof {
            prove::<int>(x);
            let prove = |y: int| y;
            prove(x);
        }
        assert(positive(x)) by { facts::lemma(x); }
        while true invariant positive(x), { step(); }
    }
    fn shadowed(prove: int) { proof { prove(0); } }
    fn local() { proof { let prove = 1; prove(0); } }
    fn skipped() { proof { missing(); facts(); } }
    trait Limits { const LIMIT: int = { proof { prove(0); } 1 }; }
    fn items() {
        const C: u32 = { proof { assert(positive(0)); } 1 };
        static S: u32 = { proof { assert(positive(1)); } 2 };
        proof { const INNER: int = { proof { prove(2); } 3 }; }
    }
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert "sample:items" not in graph.annotations
    references = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert {e.source_id for e in references} == {"sample:run"}
    assert [
        (
            e.target_id,
            dict(e.attributes)["reference_context"],
            source_slice(source.encode(), e.location),
        )
        for e in references
        if e.location
    ] == [
        ("sample:positive", "contract", "positive"),
        ("sample.facts:lemma", "proof", "prove"),
        ("sample:positive", "proof", "positive"),
        ("sample.facts:lemma", "proof", "facts::lemma"),
        ("sample:positive", "contract", "positive"),
    ]
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.CALLS] == ["sample:step"]
    assert len(graph.call_sites) == 1


def test_verus_quantified_references_respect_binders_and_closures(tmp_path: Path) -> None:
    source = """\
verus! {
    spec fn positive(x: int) -> bool { x > 0 }
    proof fn lemma(x: int) {}
    fn run(s: Seq<int>)
        requires forall|i: int| 0 <= i < s.len() ==> positive(s[i]),
            s.all(|x| positive(x)),
            exists|positive| positive(0),
        ensures forall|positive: spec_fn(int) -> bool| positive(0),
            s.all(|positive| positive(0)),
            positive(1),
    {
        assert(forall|i| positive(i));
        assert forall|i: int| positive(i) implies positive(i) by { lemma(i); }
        assert forall|positive| positive(0) implies positive(0) by { positive(0); }
        assert(positive(2));
        let closure = |x: int| { assert(positive(x)); x };
    }
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    references = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    (closure,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert closure.target_id.startswith("sample:run.$lambda@16_")
    assert clauses(graph, closure.target_id) == [("assertion", "body", "assert(positive(x))")]
    assert {e.source_id for e in references} == {"sample:run", closure.target_id}
    assert [
        (e.location.start_line, e.target_id, dict(e.attributes)["reference_context"])
        for e in references
        if e.location
    ] == [
        (5, "sample:positive", "contract"),
        (6, "sample:positive", "contract"),
        (10, "sample:positive", "contract"),
        (12, "sample:positive", "proof"),
        (13, "sample:positive", "proof"),
        (13, "sample:positive", "proof"),
        (13, "sample:lemma", "proof"),
        (15, "sample:positive", "proof"),
        (16, "sample:positive", "proof"),
    ]
    assert references[-1].source_id == closure.target_id


def test_verus_references_respect_local_patterns_and_named_results(tmp_path: Path) -> None:
    source = """\
verus! {
    spec fn valid(x: int) -> bool { true }
    fn run(items: Vec<F>, item: Option<F>) -> (valid: F)
        requires valid(0),
        ensures valid(1),
    {
        for valid in items invariant valid(2), { assert(valid(3)); }
        assert(valid(4));
        match item {
            Some(valid) => { assert(valid(5)); },
            _ => { assert(valid(6)); }
        }
        if let Some(valid) = item { assert(valid(7)); }
        else { assert(valid(8)); }
        item.unwrap()
    }
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    references = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert [
        (e.source_id, e.target_id, e.location.start_line, dict(e.attributes)["reference_context"])
        for e in references
        if e.location
    ] == [
        ("sample:run", "sample:valid", 4, "contract"),
        ("sample:run", "sample:valid", 8, "proof"),
        ("sample:run", "sample:valid", 11, "proof"),
        ("sample:run", "sample:valid", 14, "proof"),
    ]


def test_verus_invariant_attribute_resolves_local_receiver_or_argument(tmp_path: Path) -> None:
    source = """\
verus! {
    #[verifier::type_invariant]
    spec fn nonempty<T>(x: &Holder<T>) -> bool { valid(x.len) }
    struct Holder<T> { len: int, value: T }
    impl Holder<int> {
        #[verifier::type_invariant]
        pub closed spec fn wf(&self) -> bool { valid(self.len) }
    }
    #[verifier::type_invariant]
    spec fn y_inv(y: Y) -> bool { true }
    enum Y { A, B }
    spec fn valid(n: int) -> bool { n > 0 }
    #[verifier::type_invariant]
    spec fn missing(x: External) -> bool { true }
    #[verifier::type_invariant]
    spec fn nonlocal(x: other::Y) -> bool { false }
    struct int {}
    #[verifier::type_invariant]
    spec fn primitive(x: int) -> bool { false }
    #[verifier::type_invariant]
    spec fn empty(x: Y) -> bool {}
    #[verifier::type_invariant]
    spec fn invalid(x: Y, y: Y) -> bool { true }
    #[verifier::type_invariant]
    spec fn wrong_result(x: Y) -> int { 0 }
    #[verifier::type_invariant]
    fn regular(x: Y) -> bool { true }
    #[verifier::type_invariant]
    proof fn wrong_mode(x: Y) -> bool { true }
    #[verifier::opaque]
    spec fn other(x: Y) -> bool { true }
    #[verifier::type_invariant]
    spec fn ambiguous(x: D) -> bool { true }
    struct D {}
    struct D {}
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    assert set(graph.annotations) == {"sample:Holder", "sample:Y"}
    assert clauses(graph, "sample:Holder") == [
        ("invariant", "type", "valid(x.len)"),
        ("invariant", "type", "valid(self.len)"),
    ]
    assert clauses(graph, "sample:Y") == [("invariant", "type", "true")]
    assert [
        (e.source_id, e.target_id, dict(e.attributes)["reference_context"])
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES
    ] == [
        ("sample:nonempty", "sample:valid", "contract"),
        ("sample:Holder.wf", "sample:valid", "contract"),
    ]
    assert not graph.call_sites


def test_verus_proof_subclauses_and_masked_tokens_are_not_contracts(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
verus! {
    fn f() {
        assert(true) by (nonlinear_arith)
            requires 1 + 1 == 2,
        ;
        assert forall|i:int| i >= 0 implies i+1 > 0 by {}
        while true invariant /* empty */ , decreases /* nothing */, {}
    }
    spec fn known() -> bool { true }
    fn g() { assert(known() && verus!(bad())); assume(false); }
    struct S {}
    #[verifier::type_invariant]
    spec fn masked(x: S) -> bool { verus!(bad()); true }
}
""",
        strict=False,
    )
    assert graph.parse_diagnostics
    assert "sample:S" not in graph.annotations
    assert clauses(graph, "sample:f") == [
        (
            "assertion",
            "body",
            "assert(true) by (nonlinear_arith)\n            requires 1 + 1 == 2,",
        ),
        ("assertion", "body", "assert forall|i:int| i >= 0 implies i+1 > 0 by {}"),
    ]
    assert clauses(graph, "sample:g") == [("assumption", "body", "assume(false)")]
    assert not any(e.kind == EdgeKind.REFERENCES for e in graph.edges)
    assert not graph.call_sites


def test_verus_guards_cross_module_macro_and_nested_owners(tmp_path: Path) -> None:
    source = """\
#[cfg(feature = "proofs")]
mod proof {
    #[cfg(unix)]
    verus! {
        #[cfg(test)]
        fn run(x: u32) requires x > 0, {
            #[cfg(debug_assertions)] assert(x > 0);
            #[cfg(check)] while x > 0 invariant x > 0, { assume(x > 0); }
            let f = |y: u32| requires y > 0, { assert(y > 0); y };
        }
        #[cfg(api)] trait T { fn f() ensures true; }
        struct S {}
        #[cfg(inv)] #[verifier::type_invariant]
        spec fn valid(x: S) -> bool { true }
    }
    verus! { fn separate() requires true, {} }
}
"""
    graph = parse_clauses(tmp_path / "sample.rs", source)
    outer = ('feature = "proofs"', "unix")
    function = (*outer, "test")
    assert [(a.description, a.guards) for a in graph.annotations["sample.proof:run"]] == [
        ("requires x > 0,", function),
        ("assert(x > 0)", (*function, "debug_assertions")),
        ("invariant x > 0,", (*function, "check")),
        ("assume(x > 0)", (*function, "check")),
    ]
    (closure,) = [owner for owner in graph.annotations if ".$lambda@" in owner]
    assert [a.guards for a in graph.annotations[closure]] == [function, function]
    assert graph.annotations["sample.proof:T.f#specification"][0].guards == (*outer, "api")
    assert graph.annotations["sample.proof:S"][0].guards == (*outer, "inv")
    assert graph.annotations["sample.proof:separate"][0].guards == outer[:1]


def test_dafny_expect_and_initializer_expressions(tmp_path: Path) -> None:
    source = """\
predicate Ok(x: int) { x > 0 }
const P: int := /* π */ (assert Ok(1); 1)
const Q := (assume Ok(1); 2)
function Value(x: int): int { expect Ok(x); x }
method Check(x: int) {
    expect Ok(x), "positive";
    assert Ok(x);
}
"""
    graph = parse_clauses(tmp_path / "D.dfy", source)
    assert clauses(graph, "D:P") == [("assertion", "body", "assert Ok(1);")]
    assert clauses(graph, "D:Q") == [("assumption", "body", "assume Ok(1);")]
    assert clauses(graph, "D:Value") == [("assumption", "body", "expect Ok(x);")]
    assert clauses(graph, "D:Check") == [
        ("assumption", "body", 'expect Ok(x), "positive";'),
        ("assertion", "body", "assert Ok(x);"),
    ]
    assert graph.annotations["D:Check"][0].keyword == "expect"
    assert ("D:Check", "Ok(x)") in {(s.caller_id, s.syntax) for s in graph.call_sites.values()}


def test_fstar_lemma_shorthand_retains_only_the_postcondition(tmp_path: Path) -> None:
    source = """\
module M
let same (x:int) : Lemma (* π *) (x == x) = ()
val result : x:int -> Lemma (x == x) (decreases x)
val trivial : Lemma True
val trigger : x:int -> Lemma (ok x) [SMTPat (ok x)]
val explicit : Lemma (ensures True)
val missing : Lemma _
val nested : (x:int -> Lemma True) -> Tot int
val unknown : Other.Lemma True
val extra : Lemma foo bar
"""
    graph = parse_clauses(tmp_path / "M.fst", source)
    assert {owner: clauses(graph, owner) for owner in graph.annotations} == {
        "M:M.same": [("postcondition", None, "Lemma (* π *) (x == x)")],
        "M:M.result": [
            ("postcondition", None, "Lemma (x == x)"),
            ("termination", None, "decreases x"),
        ],
        "M:M.trivial": [("postcondition", None, "Lemma True")],
        "M:M.trigger": [("postcondition", None, "Lemma (ok x)")],
        "M:M.explicit": [("postcondition", None, "ensures True")],
    }
    assert graph.annotations["M:M.result"][0].keyword == "Lemma"


def test_whyml_named_results_bind_only_in_postconditions(tmp_path: Path) -> None:
    source = """\
module M
use int.Int
let r (x:int) : int = x
let f (x:int) : (r:int)
    requires { r x >= 0 }
    ensures { r = x } = r x
val pair (x:int) : (left:int, ghost right: int)
    requires { x >= 0 }
    ensures { left = right }
let rec first (x:int) : (a:int) ensures { a = x } = x
with second (x:int) : (b:int) ensures { b = x } = x
end
"""
    graph = parse_clauses(tmp_path / "M.mlw", source)
    assert clauses(graph, "M:M.f") == [
        ("precondition", None, "requires { r x >= 0 }"),
        ("postcondition", None, "ensures { r = x }"),
    ]
    assert clauses(graph, "M:M.pair") == [
        ("precondition", None, "requires { x >= 0 }"),
        ("postcondition", None, "ensures { left = right }"),
    ]
    assert clauses(graph, "M:M.first") == [("postcondition", None, "ensures { a = x }")]
    assert clauses(graph, "M:M.second") == [("postcondition", None, "ensures { b = x }")]
    assert [p.name for p in graph.nodes["M:M.pair"].parameters] == ["x"]
    assert [
        (e.kind, e.location.start_line)
        for e in graph.edges
        if e.source_id == "M:M.f" and e.target_id == "M:M.r" and e.location
    ] == [
        (EdgeKind.REFERENCES, 5),
        (EdgeKind.REFERENCES, 6),
        (EdgeKind.CALLS, 6),
    ]
    single, pair = graph.nodes["M:M.f"].return_type, graph.nodes["M:M.pair"].return_type
    assert single and single.name == "int"
    assert pair and pair.name == "(int, int)"


def test_nested_verus_closure_owns_its_references_and_preserves_captures(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.rs",
        """\
verus! {
    spec fn pred(x:int) -> bool { x > 0 }
    spec fn captured(x:int) -> bool { true }
    fn demo(captured: F) {
        let f = |x:int| |y:int| {
            assert(pred(y));
            assert(captured(x));
            y
        };
    }
}
""",
    )
    (owner,) = graph.annotations
    assert owner.startswith("sample:demo.$lambda@") and owner.count("$lambda") == 2
    assert clauses(graph, owner) == [
        ("assertion", "body", "assert(pred(y))"),
        ("assertion", "body", "assert(captured(x))"),
    ]
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.REFERENCES] == [
        (owner, "sample:pred")
    ]
    assert not [s for s in graph.call_sites.values() if s.caller_id == owner and s.syntax]
