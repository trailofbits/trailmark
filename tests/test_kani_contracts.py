"""Kani's contracts module re-exports only part of the crate's API."""

from pathlib import Path

import pytest

from tests.contract_helpers import clauses, parse_clauses
from trailmark.models import AnnotationKind
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(
    ("imports", "name"),
    [
        ("", "kani::contracts::requires"),
        ("", "::kani::contracts::requires"),
        ("use kani::contracts as c;", "c::requires"),
        ("use kani::contracts::{requires as gate};", "gate"),
        ("use ::kani::contracts::*;", "requires"),
        ("use kani::*; use kani::contracts::*;", "requires"),
        ("use kani as k; use k::contracts as c; use c::requires as gate;", "gate"),
    ],
)
def test_kani_contract_reexport_keeps_exact_owner_and_guard(
    tmp_path: Path, imports: str, name: str
) -> None:
    source = f"""\
{imports}
#[kani::requires(x > 1)] fn other(x: i32) {{}}
/* π */ #[cfg_attr(test, {name}(x > 0))]
#[kani::contracts::ensures(|r| *r == x)]
fn checked(x: i32) -> i32 {{ x }}
"""
    graph = parse_clauses(tmp_path / "app.rs", source)
    assert set(graph.annotations) == {"app:other", "app:checked"}
    assert clauses(graph, "app:other") == [("precondition", None, "#[kani::requires(x > 1)]")]
    assert clauses(graph, "app:checked") == [
        ("precondition", None, f"{name}(x > 0)"),
        ("postcondition", None, "#[kani::contracts::ensures(|r| *r == x)]"),
    ]
    pre, post = graph.annotations["app:checked"]
    assert pre.source == post.source == "parser:kani"
    assert (pre.keyword, pre.guards) == ("requires", ("test",))
    assert (post.keyword, post.guards) == ("ensures", ())
    assert not graph.call_sites


def test_kani_contract_reexports_cover_function_clauses_and_harness(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "app.rs",
        """\
use kani::contracts::{self as rules, proof_for_contract as harness};
#[rules::modifies(p)]
fn write(p: &mut i32) { *p = 1; }
#[rules::panics_if(x == 0)]
#[rules::panics_only_if(x == 0)]
fn checked(x: i32) { assert!(x != 0); }
#[cfg_attr(test, harness(checked))]
fn verify() { assert!(true); }
fn ordinary() { assert!(true); }
""",
    )
    assert set(graph.annotations) == {"app:write", "app:checked", "app:verify"}
    assert clauses(graph, "app:write") == [("frame", None, "#[rules::modifies(p)]")]
    assert clauses(graph, "app:checked") == [
        ("exceptional_condition", None, "#[rules::panics_if(x == 0)]"),
        ("exceptional_condition", None, "#[rules::panics_only_if(x == 0)]"),
    ]
    assert clauses(graph, "app:verify") == [("assertion", "body", "assert!(true)")]
    [assertion] = graph.annotations["app:verify"]
    assert assertion.source == "parser:kani" and assertion.guards == ("test",)


def test_kani_contracts_does_not_import_root_calls_or_loop_attributes(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "app.rs",
        """\
use kani::contracts::*;
use kani::contracts::check as other;
#[kani::contracts::proof]
fn sample(x: bool) {
    assume(x);
    assert(x, "x");
    check(x, "x");
    kani::contracts::assume(x);
    other(x, "x");
    assert!(x);
    #[kani::contracts::loop_invariant(x)]
    #[kani::contracts::loop_modifies(x)]
    #[kani::contracts::loop_decreases(x)]
    while x { break; }
    kani::assume(x);
}
""",
    )
    assert clauses(graph, "app:sample") == [("assumption", "body", "kani::assume(x)")]
    assert [site["syntax"] for site in QueryEngine.from_graph(graph).call_sites("app:sample")] == [
        "assume(x)",
        'assert(x, "x")',
        'check(x, "x")',
        "kani::contracts::assume(x)",
        'other(x, "x")',
        "kani::assume(x)",
    ]


def test_kani_contract_binding_stays_local_and_conditional(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "app.rs",
        """\
mod kani { pub mod contracts {} }
#[kani::contracts::requires(x)] fn hidden(x: bool) {}
#[::kani::contracts::requires(y)] fn visible(y: bool) {}
#[cfg(test)] use ::kani::contracts::requires as gate;
#[gate(z)] fn conditional(z: bool) {}
""",
    )
    assert set(graph.annotations) == {"app:visible", "app:conditional"}
    [confirmed] = graph.annotations["app:visible"]
    assert confirmed.source == "parser:kani" and confirmed.kind == AnnotationKind.PRECONDITION
    [candidate] = graph.annotations["app:conditional"]
    assert candidate.kind == AnnotationKind.CONTRACT_CANDIDATE
    assert candidate.confidence == "uncertain"
    assert candidate.possible_kind == AnnotationKind.PRECONDITION
