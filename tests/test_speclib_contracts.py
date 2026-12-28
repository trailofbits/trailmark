"""Python hacspec contract shapes and binding evidence."""

from pathlib import Path

import pytest

from tests.contract_helpers import clauses, parse_clauses, source_slice
from trailmark.models import AnnotationKind, NodeKind
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_python_hacspec_preserves_argument_values_and_real_calls(tmp_path: Path) -> None:
    source = """\
from __future__ import annotations
from lib.speclib import contract3 as c3, refine, refine_t
import hacspec.speclib as sp
Pos, make_pos = refine(int, lambda x: x > 0)
Even = refine_t(f=lambda x: x % 2 == 0, t=int)
class Foo:
    value: refine_t(int, positive)
    @c3(post=lambda self, x, r: x == r, pre=admissible)
    def run(self, x: sp.refine_t(int, positive)) -> sp.contract(int,
           lambda x: x > 1,  # π
           post=lambda x, r: r >= x):
       return x
def run(v: int) -> refine_t(int, positive): return v

"""
    graph = parse_clauses(tmp_path / "sample.py", source)
    assert clauses(graph, "sample:Pos#specification") == [("invariant", "type", "lambda x: x > 0")]
    assert clauses(graph, "sample:Even#specification") == [
        ("invariant", "type", "lambda x: x % 2 == 0")
    ]
    assert graph.nodes["sample:Even#specification"].kind == NodeKind.SPECIFICATION
    assert dict(graph.nodes["sample:Even#specification"].attributes) == {
        "declaration_role": "refinement_type",
        "declaration_only": True,
    }
    assert clauses(graph, "sample:Foo") == [("invariant", "field", "positive")]
    assert clauses(graph, "sample:Foo.run") == [
        ("postcondition", None, "lambda self, x, r: x == r"),
        ("precondition", None, "admissible"),
        ("precondition", "parameter", "positive"),
        ("precondition", None, "lambda x: x > 1"),
        ("postcondition", None, "lambda x, r: r >= x"),
    ]
    assert clauses(graph, "sample:run") == [("postcondition", "result", "positive")]
    assert {a.source for v in graph.annotations.values() for a in v} == {"parser:hacspec_python"}
    result = graph.annotations["sample:Foo.run"][-1]
    assert result.keyword == "contract"
    assert result.enclosing_location and source_slice(
        source.encode(), result.enclosing_location
    ).startswith("sp.contract(int,")
    assert [s.syntax for s in graph.call_sites.values()] == [
        "refine(int, lambda x: x > 0)",
        "refine_t(f=lambda x: x % 2 == 0, t=int)",
        "c3(post=lambda self, x, r: x == r, pre=admissible)",
    ]


def test_inline_refine_predicates_in_speclib_signatures(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from __future__ import annotations
from lib.speclib import *
class Item:
    count: refine(int, positive)
def limit(x: refine(int, lambda v: v < 10),
          y: refine_t(int, small) = 0) -> refine(int, nonnegative):
    return x + y
""",
    )
    assert clauses(graph, "sample:Item") == [("invariant", "field", "positive")]
    assert clauses(graph, "sample:limit") == [
        ("precondition", "parameter", "lambda v: v < 10"),
        ("precondition", "parameter", "small"),
        ("postcondition", "result", "nonnegative"),
    ]
    assert all(a.source == "parser:hacspec_python" for v in graph.annotations.values() for a in v)


def test_decorators_follow_final_ids_and_wildcard_provenance(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from speclib import *
@contract3(one, two)
def repeated(): pass
@contract3(three, four)
def repeated(): pass
@contract3(outer_pre, outer_post)
def outer():
    @contract3(inner_pre, inner_post)
    def inner(): pass
    return inner()
""",
    )
    assert {owner: [a.description for a in v] for owner, v in graph.annotations.items()} == {
        "sample:repeated@3_0": ["one", "two"],
        "sample:repeated": ["three", "four"],
        "sample:outer": ["outer_pre", "outer_post"],
        "sample:outer.inner": ["inner_pre", "inner_post"],
    }
    assert all(a.source == "parser:hacspec_python" for v in graph.annotations.values() for a in v)


def test_repeated_type_names_and_parenthesized_predicates(tmp_path: Path) -> None:
    source = """\
from speclib import refine_t, refine, contract3
T = refine_t(int, p)
T = (refine_t(int, q))
X, Y, Z = refine(int, ignored)
@(contract3(p, q))
def f(): pass
@outside.contract3(p, q)
def unrelated(): pass
"""
    graph = parse_clauses(tmp_path / "sample.py", source)
    second = source.encode().index(b"T = (")
    assert {k: [a.description for a in v] for k, v in graph.annotations.items()} == {
        "sample:T#specification": ["p"],
        f"sample:T#specification@{second}": ["q"],
        "sample:f": ["p", "q"],
    }


def test_unresolved_refinements_stay_candidates_on_the_module(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        "T = refine_t(int, is_t)\nU, check = refine(int, is_u)\n",
    )
    assert set(graph.annotations) == {"sample"}
    assert not any(unit.kind == NodeKind.SPECIFICATION for unit in graph.nodes.values())
    assert clauses(graph, "sample") == [
        ("contract_candidate", "type", "is_t"),
        ("contract_candidate", "type", "is_u"),
    ]
    assert all(
        a.possible_kind == AnnotationKind.INVARIANT and a.confidence == "uncertain"
        for a in graph.annotations["sample"]
    )
    assert not QueryEngine.from_graph(graph).nodes_with_annotation(AnnotationKind.INVARIANT)


def test_wildcard_bindings_respect_source_order_and_saved_aliases(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
@contract3(a, b)
def before(): pass
from lib.speclib import *
saved = contract3
@contract3(a, b)
def after(): pass
def contract3(a, b): pass
@contract3(a, b)
def hidden(): pass
@saved(p, q)
def aliased(): pass
""",
    )
    assert {k: [a.source for a in v] for k, v in graph.annotations.items()} == {
        "sample:before": ["parser:python"] * 2,
        "sample:after": ["parser:hacspec_python"] * 2,
        "sample:aliased": ["parser:hacspec_python"] * 2,
    }
    assert clauses(graph, "sample:aliased") == [
        ("precondition", None, "p"),
        ("postcondition", None, "q"),
    ]


def test_python_unresolved_candidates_do_not_enter_ordinary_queries(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from unrelated import contract3 as other
@other(a,b)
def ignored(): pass
@contract3(p,q)
def unknown(): pass
def wrap(contract3):
    @contract3(a,b)
    def local(): pass
    return local
def contract3(a,b): pass
@contract3(a,b)
def hidden(): pass
@factory().contract3(a,b)
def dynamic(): pass

""",
    )
    assert set(graph.annotations) == {"sample:unknown"}
    a, b = graph.annotations["sample:unknown"]
    assert (a.description, b.description) == ("p", "q")
    assert (a.possible_kind, b.possible_kind) == (
        AnnotationKind.PRECONDITION,
        AnnotationKind.POSTCONDITION,
    )
    assert all(
        c.kind == AnnotationKind.CONTRACT_CANDIDATE
        and c.confidence == "uncertain"
        and c.source == "parser:python"
        for c in (a, b)
    )
    engine = QueryEngine.from_graph(graph)
    assert engine.nodes_with_annotation(AnnotationKind.PRECONDITION) == []
    assert engine.annotations_of("unknown", AnnotationKind.POSTCONDITION) == []


def test_return_annotation_keeps_python_evaluation_diagnostic(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from speclib import contract
def f(x: int) -> contract(int, lambda x: x > 0, lambda x, r: x == r):
    return consume(x)
""",
        strict=False,
    )
    assert len(graph.parse_diagnostics) == 1
    assert "annotation calls" in graph.parse_diagnostics[0].message
    assert clauses(graph, "sample:f") == [
        ("precondition", None, "lambda x: x > 0"),
        ("postcondition", None, "lambda x, r: x == r"),
    ]
    assert [s.syntax for s in graph.call_sites.values()] == ["consume(x)"]


def test_shadowing_competing_stars_and_conditional_imports_are_conservative(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from speclib import *
from unrelated import *
@contract3(one, two)
def ambiguous(): pass
if debug:
    from speclib import contract3
@contract3(three, four)
def maybe(): pass
from speclib import contract3
@contract3(a, b)
def bound(): pass
contract3 = lambda *args: None
@contract3(c, d)
def hidden(): pass
""",
    )
    assert [a.kind for a in graph.annotations["sample:bound"]] == [
        AnnotationKind.PRECONDITION,
        AnnotationKind.POSTCONDITION,
    ]
    engine = QueryEngine.from_graph(graph)
    assert [n["name"] for n in engine.nodes_with_annotation(AnnotationKind.PRECONDITION)] == [
        "bound"
    ]
    for name in ("ambiguous", "maybe"):
        assert len(engine.annotations_of(name, AnnotationKind.CONTRACT_CANDIDATE)) == 2


def test_unrecognized_call_shapes_and_other_contexts_are_ignored(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from __future__ import annotations
from speclib import contract3, contract, refine, refine_t
@contract3(*checks)
def a(): pass
@contract3(p, pre=q)
def b(): pass
@contract3(p, q, r)
def c(): pass
@contract3(p for p in checks)
def generator(): pass
def d() -> contract(int, p): pass
def e() -> str:
    return contract(int, p, q)
@contract(int, p, q)
def f() -> contract3(p, q): pass
def g() -> list[refine_t(int, p)]: pass
def h():
    local: refine_t(int, p)
    t, constructor = refine(int, p)
    assert p()
module_value: refine_t(int, p)
unrelated + refine_t(int, p)
value = refine(int, p)
ordinary = contract3(p, q)
s = "@contract3(p,q)"
# @contract3(p, q)
""",
    )
    assert not graph.annotations


def test_invalid_python_arguments_and_unrelated_wildcard(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from unrelated import *
@contract3(a, b)
def unknown(): pass
from speclib import contract3, refine, refine_t
@contract3(unknown=one, bad=two)
def bad_keyword(): pass
@contract3(pre=one, two)
def wrong_order(): pass
@contract3(a, b)
class NotAFunction: pass
_, new_t = refine(int, positive)
@contract3(a, +)
def broken(): pass
@contract3(a, b,,)
def extra_comma(): pass
""",
        strict=False,
    )
    assert graph.parse_diagnostics
    assert set(graph.annotations) == {"sample:unknown"}
    assert all(
        a.kind == AnnotationKind.CONTRACT_CANDIDATE for a in graph.annotations["sample:unknown"]
    )
    assert not any(n.kind == NodeKind.SPECIFICATION for n in graph.nodes.values())


def test_speclib_member_writes_follow_receiver_and_source_order(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
import speclib as sp
import other
def unrelated(pre, post):
    return lambda f: f
saved = sp.contract3
other.contract3 = unrelated
@sp.contract3(p, q)
def before(): pass
alias = sp
alias.contract3 = unrelated
@sp.contract3(p, q)
def after(): pass
@saved(p, q)
def earlier_binding(): pass
from speclib import contract3
@contract3(p, q)
def later_import(): pass
sp.contract3 = saved
@sp.contract3(p, q)
def restored(): pass
class Swap:
    replacement = unrelated
    sp.contract3 = replacement
@sp.contract3(p, q)
def after_class(): pass
""",
    )
    assert set(graph.annotations) == {"sample:before", "sample:earlier_binding", "sample:restored"}
    for owner in graph.annotations:
        assert clauses(graph, owner) == [
            ("precondition", None, "p"),
            ("postcondition", None, "q"),
        ]


def test_conditional_speclib_aliases_preserve_candidates(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
from __future__ import annotations
if enabled:
    from speclib import contract3 as spec
    import lib.speclib as sp
else:
    from other import contract3 as spec
    import other as sp
@spec(p, q)
def decorated(): pass
def annotated() -> sp.contract(int, p, q): pass
import speclib as s
if debug:
    s.contract3 = other
@s.contract3(p, q)
def conditional(): pass
if enabled:
    from other import contract3 as unrelated
@unrelated(p, q)
def unrelated_source(): pass
""",
    )
    assert set(graph.annotations) == {"sample:decorated", "sample:annotated", "sample:conditional"}
    for pair in graph.annotations.values():
        assert [a.possible_kind for a in pair] == [
            AnnotationKind.PRECONDITION,
            AnnotationKind.POSTCONDITION,
        ]
        assert all(a.confidence == "uncertain" for a in pair)
    engine = QueryEngine.from_graph(graph)
    assert not engine.nodes_with_annotation(AnnotationKind.PRECONDITION)
    assert not engine.nodes_with_annotation(AnnotationKind.POSTCONDITION)
    assert len(engine.nodes_with_annotation(AnnotationKind.CONTRACT_CANDIDATE)) == 3


def test_assigned_speclib_aliases_and_class_definition_order(tmp_path: Path) -> None:
    graph = parse_clauses(
        tmp_path / "sample.py",
        """\
import speclib as sp
import other
class Verified:
    @sp.contract3(first, second)
    def before(self): pass
factory = sp.contract3
if debug:
    factory = other.contract3
@factory(a, b)
def invoked(): pass
if debug:
    alias = sp
else:
    alias = other
alias.contract3 = other.contract3
@sp.contract3(c, d)
def reassigned(): pass
import other as sp
@sp.contract3(e, f)
def ignored(): pass
""",
    )
    assert set(graph.annotations) == {
        "sample:Verified.before",
        "sample:invoked",
        "sample:reassigned",
    }
    assert clauses(graph, "sample:Verified.before") == [
        ("precondition", None, "first"),
        ("postcondition", None, "second"),
    ]
    for name in ("invoked", "reassigned"):
        rows = graph.annotations[f"sample:{name}"]
        assert [a.possible_kind for a in rows] == [
            AnnotationKind.PRECONDITION,
            AnnotationKind.POSTCONDITION,
        ]
        assert all(
            a.kind == AnnotationKind.CONTRACT_CANDIDATE and a.confidence == "uncertain"
            for a in rows
        )
