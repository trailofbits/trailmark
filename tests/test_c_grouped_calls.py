"""A named C function can be parenthesized without invoking a same-named macro."""

from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("callee", ["serve", "(serve)", "(( /* chosen */ serve ))"])
@pytest.mark.parametrize("moved", [False, True])
def test_grouping_preserves_the_direct_target_and_call_site(
    tmp_path: Path, callee: str, moved: bool
) -> None:
    definition = "int serve(int n) {return n;}\n"
    if moved:
        (tmp_path / "owner.c").write_text(definition)
        definition = "int serve(int);\n"
    expression = f"{callee}(17)"
    prefix = "int invoke(void) {return "
    (tmp_path / "app.c").write_text(definition + prefix + expression + ";}\n")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    q = QueryEngine.from_graph(graph)
    target = r"owner\.c:serve" if moved else r"app\.c:serve"
    edges = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.source_id, e.target_id) for e in edges] == [(r"app\.c:invoke", target)]
    assert edges[0].confidence == (EdgeConfidence.INFERRED if moved else EdgeConfidence.CERTAIN)
    assert not dict(edges[0].attributes).get("indirect_call")
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        assert engine.paths_between(r"app\.c:invoke", target) == [[r"app\.c:invoke", target]]
        (site,) = engine.call_sites("invoke")
        assert site["syntax"] == expression
        assert site["arguments"][0]["expression"] == "17"
        assert site["location"] == {
            "file_path": str(tmp_path / "app.c"),
            "start_line": 2,
            "start_col": len(prefix),
            "end_line": 2,
            "end_col": len(prefix + expression),
        }


def test_grouping_suppresses_a_function_like_macro_at_only_that_site(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text("""int serve(int n) { return n; }
int spare(int n) { return n+1; }
#define serve(x) spare(x)
int invoke(void) { return serve(1) + (serve)(2); }
""")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    edges = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.target_id, e.confidence) for e in edges] == [
        (r"app\.c:spare", EdgeConfidence.INFERRED),
        (r"app\.c:serve", EdgeConfidence.CERTAIN),
    ]
    assert dict(edges[0].attributes)["macro_wrapper"] == "serve"
    assert not edges[1].attributes
    assert [m["syntax"] for m in QueryEngine.from_graph(graph).call_sites("invoke")] == [
        "serve(1)",
        "(serve)(2)",
    ]


def test_grouping_preserves_shadowing_and_other_indirect_calls(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text("""typedef int (*Handler)(int);
int serve(int n) {return n;}
int spare(int n) {return n+1;}
Handler factory(void) { return spare; }
int callback(Handler serve) { return ((serve))(1); }
int local(void) { Handler serve = spare; return (serve)(2); }
int conditional(int flag) { return (flag ? serve : spare)(3); }
int dereference(Handler fn) { return (*fn)(4); }
int returned(void) { return ((factory()))(5); }
int sibling(void) { return (serve)(6); }
""")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    module = r"app\.c:"
    edges = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [
        (e.source_id, e.target_id) for e in edges if graph.nodes[e.target_id].kind != NodeKind.PROXY
    ] == [(module + "returned", module + "factory"), (module + "sibling", module + "serve")]
    blocked = {e.source_id: e for e in edges if graph.nodes[e.target_id].kind == NodeKind.PROXY}
    assert set(blocked) == {
        module + name for name in ("callback", "local", "conditional", "dereference", "returned")
    }
    for owner, edge in blocked.items():
        assert edge.confidence == EdgeConfidence.UNCERTAIN
        attrs = dict(edge.attributes)
        if owner in {module + "callback", module + "local"}:
            assert attrs["binding_reason"] == "lexical_callable"
        else:
            assert attrs["indirect_call"]


def test_visible_object_macro_can_still_replace_a_grouped_designator(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text("""int serve(int n) {return n;}
int spare(int n) {return n+1;}
int before(void) {return (serve)(17);}
#define serve spare
int after(void) {return (serve)(17);}
""")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    before, after = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert before.target_id == r"app\.c:serve"
    assert graph.nodes[after.target_id].kind == NodeKind.PROXY
    assert dict(after.attributes)["binding_blocked"] is True


def test_typedef_cast_with_trivia_retains_only_its_operand_call(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text("""typedef int Value;
int read_value(void) {return 17;}
int invoke(void) {return ( /* type */ Value )(read_value());}
""")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        (r"app\.c:invoke", r"app\.c:read_value")
    ]


@pytest.mark.parametrize(
    ("source", "owner", "gap"),
    [
        (
            "#define DECL(n) DECL(n)\nvoid helper(void) {}\nDECL(left) { (helper)(); }\n",
            "DECL(left)",
            "macro_signature_unresolved",
        ),
        (
            "#define BLOCK if (1)\nvoid helper(void) {}\n"
            "void action(void) {\n BLOCK { (helper)(); }\n}\n",
            "action",
            "syntax_recovered",
        ),
    ],
)
def test_grouped_target_requires_an_intact_owner(
    tmp_path: Path, source: str, owner: str, gap: str
) -> None:
    (tmp_path / "app.c").write_text(source + "void clean(void) { (helper)(); }\n")
    graph = parse_directory(str(tmp_path), "c")
    uncertain, clean = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert uncertain.source_id == r"app\.c:" + owner
    assert graph.nodes[uncertain.target_id].kind == NodeKind.PROXY
    assert uncertain.confidence == EdgeConfidence.UNCERTAIN
    assert dict(uncertain.attributes)[gap] is True
    assert dict(uncertain.attributes)["binding_blocked"] is True
    assert (clean.source_id, clean.target_id) == (r"app\.c:clean", r"app\.c:helper")
    assert clean.confidence == EdgeConfidence.CERTAIN


@pytest.mark.parametrize("header", [None, "typedef int Choice;", "int Choice(int);"])
def test_unknown_preprocessing_keeps_the_cast_candidate_and_nested_call(
    tmp_path: Path, header: str | None
) -> None:
    app = tmp_path / "app.c"
    if header:
        (tmp_path / "kind.h").write_text(header + "\n")
    (tmp_path / "other.c").write_text("int Choice(int x) { return x + 1; }\n")
    expression = "( /* type or function */ Choice )(read_value(17))"
    prefix = "int invoke(void) { return "
    body = f"int read_value(int n) {{ return n; }}\n{prefix}{expression}; }}\n"
    app.write_text('#include "kind.h"\n' + body)
    graph = parse_directory(str(tmp_path), "c", strict=True)
    assert not graph.parse_diagnostics
    owner, other = r"app\.c:invoke", r"other\.c:Choice"
    outer, inner = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert outer.source_id == inner.source_id == owner
    assert graph.nodes[outer.target_id].kind == NodeKind.PROXY
    assert outer.confidence == EdgeConfidence.UNCERTAIN
    assert dict(outer.attributes)["binding_blocked"] and dict(outer.attributes)["indirect_call"]
    assert (inner.target_id, inner.confidence) == (r"app\.c:read_value", EdgeConfidence.CERTAIN)
    q = QueryEngine.from_graph(graph)
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        assert engine.paths_between(owner, other) == []
        candidate, operand = engine.call_sites(owner)
        assert candidate["syntax"] == expression
        assert candidate["location"] == {
            "file_path": str(app),
            "start_line": 3,
            "start_col": len(prefix),
            "end_line": 3,
            "end_col": len(prefix + expression),
        }
        assert candidate["arguments"][0]["expression"] == operand["syntax"] == "read_value(17)"
        assert candidate["bindings"] == [{"target_id": outer.target_id, "confidence": "uncertain"}]
        assert operand["bindings"] == [{"target_id": inner.target_id, "confidence": "certain"}]

    if header:
        # Exposing the same declaration in the translation unit decides the site.
        app.write_text(header + "\n" + body)
        expanded = QueryEngine.from_directory(str(tmp_path), language="c", strict=True)
        sites = expanded.call_sites(owner)
        assert sites[-1]["syntax"] == "read_value(17)"
        if header.startswith("typedef"):
            assert len(sites) == 1
            assert expanded.paths_between(owner, other) == []
        else:
            assert sites[0]["syntax"] == expression
            assert sites[0]["bindings"] == [{"target_id": other, "confidence": "inferred"}]
            assert expanded.paths_between(owner, other) == [[owner, other]]


def test_grouped_external_names_distinguish_empty_arguments_and_extra_groups(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.c").write_text("""#include "external.h"
int invoke(int x) {
    return (zero)( /* empty */ ) + (( /* group */ one ))(x) + (two)(x, 1);
}
""")
    (tmp_path / "external.c").write_text("""int zero(void) {return 0;}
int one(int x) {return x;}
int two(int a, int b) {return a + b;}
""")
    q = QueryEngine.from_directory(str(tmp_path), language="c", strict=True)
    zero, one, two = q.call_sites("invoke")
    assert not zero["arguments"]
    assert zero["bindings"] == [{"target_id": r"external\.c:zero", "confidence": "inferred"}]
    assert one["bindings"] == [{"target_id": r"external\.c:one", "confidence": "inferred"}]
    # The operand of a cast could be a comma expression.
    assert [arg["expression"] for arg in two["arguments"]] == ["x", "1"]
    assert two["bindings"][0]["confidence"] == "uncertain"
    assert not q.paths_between("invoke", r"external\.c:two")


def test_grouped_calls_with_directives_obey_visible_bindings(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text("""#include "external.h"
int declared(int);
int direct(int n) {return n;}
int invoke(int n) {
    int local(int);
    return (declared)(n) + (direct)(n) + (local)(n) + (later)(n);
}
int later(int n) {return n;}
int parameter(int (*direct)(int)) {return (direct)(2);}
int shadow(void) {int (*direct)(int) = declared; return (direct)(3);}
""")
    (tmp_path / "external.c").write_text("""int declared(int n) {return n;}
int local(int n) {return n;}
""")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    q = QueryEngine.from_graph(graph)
    declared, direct, local, later = q.call_sites("invoke")
    assert declared["bindings"] == [
        {"target_id": r"external\.c:declared", "confidence": "inferred"}
    ]
    assert direct["bindings"] == [{"target_id": r"app\.c:direct", "confidence": "certain"}]
    assert local["bindings"] == [{"target_id": r"external\.c:local", "confidence": "inferred"}]
    assert later["bindings"][0]["confidence"] == "uncertain"
    assert not q.paths_between("invoke", "later")
    for owner in ("parameter", "shadow"):
        [edge] = [
            e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == rf"app\.c:{owner}"
        ]
        assert edge.confidence == EdgeConfidence.UNCERTAIN
        assert dict(edge.attributes)["binding_reason"] == "lexical_callable"
        assert not q.paths_between(owner, "direct")
