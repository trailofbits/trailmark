"""Calls through a grouped C factory result have two distinct evaluation sites."""

from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_BASE = """typedef int (*Handler)(int);
int spare(int n) {return n + 1;}
Handler factory(void) {return spare;}
"""
_MODULE = r"app\.c:"


@pytest.mark.parametrize(
    ("expression", "producer"),
    [
        ("factory()(17)", "factory()"),
        ("(factory())(17)", "factory()"),
        ("((factory()))(17)", "factory()"),
        ("(factory /* choose */ (/*none*/))(17)", "factory /* choose */ (/*none*/)"),
    ],
)
@pytest.mark.parametrize("moved", [False, True])
def test_grouped_producer_and_indirect_target_have_distinct_sites(
    tmp_path: Path, expression: str, producer: str, moved: bool
) -> None:
    source = _BASE
    if moved:
        (tmp_path / "owner.c").write_text(_BASE)
        source = "typedef int (*Handler)(int);\nHandler factory(void);\n"
    prefix = "int invoke(void) {return "
    path = tmp_path / "app.c"
    path.write_text(source + prefix + expression + ";}\nint sibling(void) {return 0;}\n")
    graph = parse_directory(str(tmp_path), "c", strict=True)
    caller = _MODULE + "invoke"
    target = (r"owner\.c:" if moved else _MODULE) + "factory"
    edges = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    direct = [e for e in edges if graph.nodes[e.target_id].kind != NodeKind.PROXY]
    assert [(e.source_id, e.target_id) for e in direct] == [(caller, target)]
    assert direct[0].confidence == (EdgeConfidence.INFERRED if moved else EdgeConfidence.CERTAIN)
    assert not dict(direct[0].attributes).get("indirect_call")
    indirect = [e for e in edges if graph.nodes[e.target_id].kind == NodeKind.PROXY]
    assert [(e.source_id, e.confidence) for e in indirect] == [(caller, EdgeConfidence.UNCERTAIN)]
    assert dict(indirect[0].attributes)["indirect_call"] is True
    assert dict(indirect[0].attributes)["binding_blocked"] is True
    q = QueryEngine.from_graph(graph)
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        assert engine.paths_between(caller, target) == [[caller, target]]
        assert not engine.call_sites("sibling")
        sites = sorted(engine.call_sites(caller), key=lambda s: len(s["syntax"]), reverse=True)
        assert [(s["syntax"], [a["expression"] for a in s["arguments"]]) for s in sites] == [
            (expression, ["17"]),
            (producer, []),
        ]
        for site, edge in zip(sites, (indirect[0], direct[0]), strict=True):
            assert site["caller_id"] == caller and site["execution"] == "call"
            assert not site["gaps"] and site["receiver"] is None
            col = len(prefix) + expression.index(site["syntax"])
            line = source.count("\n") + 1
            assert site["location"] == {
                "file_path": str(path),
                "start_line": line,
                "end_line": line,
                "start_col": col,
                "end_col": col + len(site["syntax"]),
            }
            assert edge.location is not None and edge.location.start_col == col


def test_top_level_commas_separate_arguments_but_a_grouped_comma_stays_one(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text("""typedef int (*Handler)(int, int, int);
int combine(int x, int y, int z) {return x + y + z;}
Handler factory(void) {return combine;}
int invoke(int n) {
    int x = 1;
    return (factory())((x++, 3), /* next */ n + 5,
                       6);
}
""")
    q = QueryEngine.from_directory(str(tmp_path), language="c")
    assert not q.parse_diagnostics()
    sites = q.call_sites("invoke")
    assert [s["syntax"] for s in sites] == [
        "(factory())((x++, 3), /* next */ n + 5,\n                       6)",
        "factory()",
    ]
    assert not sites[1]["arguments"]
    assert [
        (
            arg["index"],
            arg["expression"],
            arg["location"]["start_line"],
            arg["location"]["start_col"],
        )
        for arg in sites[0]["arguments"]
    ] == [(0, "(x++, 3)", 6, 23), (1, "n + 5", 6, 44), (2, "6", 7, 23)]


@pytest.mark.parametrize(
    "source",
    [
        "typedef int Value;\nint invoke(void) {return (Value)(17);}",
        "int invoke(void) {return (int)(17);}",
        "int invoke(void) {return (factory(int n))(17);}",
        "int invoke(void) {return (factory())17;}",
        "Handler invoke(void) {typedef int factory; return (factory (*)(int))(spare);}",
        "int invoke(void) {return sizeof((factory())(17));}",
        "#define factory() spare\nint invoke(void) {return (factory())(17);}",
        "int invoke(void) {return (unknown())(17);}",
    ],
)
def test_cast_nested_pointer_and_uncertain_syntax_do_not_create_calls(
    tmp_path: Path, source: str
) -> None:
    (tmp_path / "app.c").write_text(_BASE + source + "\n")
    q = QueryEngine.from_directory(str(tmp_path), language="c")
    assert not q.parse_diagnostics()
    assert not q.call_sites("invoke")


@pytest.mark.parametrize(
    "source",
    [
        "int invoke(Factory factory) {return (factory())(17);}",
        "int invoke(void) {Factory factory = other; return (factory())(17);}",
    ],
)
def test_local_factory_value_cannot_bind_the_global_function(tmp_path: Path, source: str) -> None:
    (tmp_path / "app.c").write_text(
        _BASE
        + "typedef Handler (*Factory)(void);\nHandler other(void) {return spare;}\n"
        + source
        + "\nint next(void) {return (factory())(17);}\n"
    )
    graph = parse_directory(str(tmp_path), "c", strict=True)
    direct = [
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and graph.nodes[edge.target_id].kind != NodeKind.PROXY
    ]
    assert direct == [(_MODULE + "next", _MODULE + "factory")]


@pytest.mark.parametrize(
    ("factory", "present"),
    [
        ("int (*factory(void))(int) {return spare;}", True),
        ("Handler factory() {return spare;}", True),
        ("Handler factory(int n) {return spare;}", False),
        ("Handler factory(int n);", False),
    ],
)
def test_producer_arity_uses_the_declaring_function_not_the_returned_type(
    tmp_path: Path, factory: str, present: bool
) -> None:
    (tmp_path / "app.c").write_text(
        "typedef int (*Handler)(int);\nint spare(int n) {return n + 1;}\n"
        + factory
        + "\nint invoke(void) {return (factory())(17);}\n"
    )
    q = QueryEngine.from_directory(str(tmp_path), language="c")
    assert not q.parse_diagnostics()
    assert [s["syntax"] for s in q.call_sites("invoke")] == (
        ["(factory())(17)", "factory()"] if present else []
    )


def test_missing_operand_blocks_only_the_broken_application(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text(
        _BASE + "int broken(void) {return (factory())(17 + );}\n"
        "int intact(void) {return (factory())(17);}\n"
    )
    q = QueryEngine.from_directory(str(tmp_path), language="c")
    assert [row["location"]["start_line"] for row in q.parse_diagnostics()] == [4]
    assert not q.call_sites("broken")
    assert [s["syntax"] for s in q.call_sites("intact")] == ["(factory())(17)", "factory()"]


def test_recovered_body_disables_cast_resolution_only_for_its_owner(tmp_path: Path) -> None:
    (tmp_path / "app.c").write_text(
        _BASE + "void action(void) {\n BLOCK { spare(1); (factory())(17); }\n}\n"
        "void clean(void) { (factory())(17); }\n"
    )
    graph = parse_directory(str(tmp_path), "c")
    recovered = dict(graph.nodes[_MODULE + "action"].attributes)
    assert recovered["syntax_recovered"] and recovered["parse_incomplete"]
    assert not dict(graph.nodes[_MODULE + "clean"].attributes).get("parse_incomplete")
    engine = QueryEngine.from_graph(graph)
    assert [s["syntax"] for s in engine.call_sites("action")] == ["spare(1)"]
    assert {s["syntax"] for s in engine.call_sites("clean")} == {"factory()", "(factory())(17)"}


def test_conditional_recovery_cannot_invent_a_factory_call(tmp_path: Path) -> None:
    # Both branches contain an ordinary call and an ambiguous cast. A recovered
    # profile supplies no evidence that preprocessing preserves the factory name.
    (tmp_path / "app.c").write_text(
        _BASE
        + """void action(int b) {
#ifdef TLS
    if (b) {
#ifdef PSK
        if (b) {} else {
#endif
            spare(1); (factory())(17);
#ifdef PSK
        }
#endif
    } else
#endif
    { spare(2); (factory())(18); }
}
"""
    )
    graph = parse_directory(str(tmp_path), "c")
    attributes = dict(graph.nodes[_MODULE + "action"].attributes)
    assert attributes["conditional_source"] and attributes["syntax_recovered"]
    assert attributes["parse_incomplete"]
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.source_id, e.target_id, e.confidence) for e in calls] == [
        (_MODULE + "action", _MODULE + "spare", EdgeConfidence.UNCERTAIN)
    ] * 2
    sites = QueryEngine.from_graph(graph).call_sites("action")
    assert sorted(site["syntax"] for site in sites) == ["spare(1)", "spare(2)"]
