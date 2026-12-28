"""C++ operand syntax should not create runtime calls or callback values."""

import json
from pathlib import Path

import pytest

from tests.parse_work import parse_work
from trailmark.models import EdgeConfidence, EdgeKind, TypeRef
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_unevaluated_operands_remove_only_their_callers_and_throw_paths(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    path.write_text(
        """int source() { throw 1; }
int size() { return source(); }
int type() { int x = source(); return x; }
bool check() { return source(); }
int use() { return source(); }
"""
    )
    before = QueryEngine.from_graph(parse_file(str(path), "cpp"))
    assert sorted(u["name"] for u in before.callers_of("source")) == [
        "check",
        "size",
        "type",
        "use",
    ]
    path.write_text(
        """int source() { throw 1; }
int size() { return sizeof((source())); }
int type() { decltype((source())) x = 2; return x; }
bool check() { return noexcept /* operator */ ((source())); }
int use() { return source(); }
"""
    )
    graph = parse_file(str(path), "cpp")
    assert not graph.parse_diagnostics
    engine = QueryEngine.from_graph(graph)
    assert [u["id"] for u in engine.callers_of("source")] == ["app:use"]
    assert set(graph.nodes) == {"app", "app:source", "app:use", "app:size", "app:type", "app:check"}
    (call,) = (edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert (call.source_id, call.target_id, call.confidence) == (
        "app:use",
        "app:source",
        EdgeConfidence.CERTAIN,
    )
    (site,) = graph.call_sites.values()
    assert (site.caller_id, site.syntax, site.location.start_line) == ("app:use", "source()", 5)
    assert site.location == call.location
    inventory = engine.caller_inventory("source")
    assert [item["call_site_id"] for item in inventory["incoming"]] == [site.id]
    assert not inventory["candidates"]
    trace = engine.error_trace("source")
    (route,) = trace["paths"]
    assert route["outcome"] == "graph_boundary"
    assert [(step["node_id"], step["action"]) for step in route["steps"]] == [
        ("app:source", "throw"),
        ("app:use", "caller"),
    ]
    assert route["steps"][1]["call_site_id"] == site.id
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.error_trace("source") == trace
    assert restored.caller_inventory("source") == inventory
    assert restored.diff_against(before)["edges"] == {
        "added": [],
        "removed": [
            {"source": name, "target": "app:source", "kind": "calls", "confidence": "certain"}
            for name in ("app:check", "app:size", "app:type")
        ],
    }


def test_noexcept_declaration_keeps_evaluated_argument_and_termination(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    expression = "sink(noexcept((source())), source())"
    path.write_text(
        "int source() { throw 1; }\n"
        "int sink(bool flag, int value) { return value; }\n"
        f"int active() noexcept {{ return {expression}; }}\n"
    )
    graph = parse_file(str(path), "cpp")
    assert not graph.parse_diagnostics
    engine = QueryEngine.from_graph(graph)
    outer, argument = engine.call_sites("active")
    assert (outer["syntax"], argument["syntax"]) == (expression, "source()")
    assert argument["location"]["start_col"] == outer["location"]["start_col"] + expression.rindex(
        "source()"
    )
    assert argument["bindings"] == [{"target_id": "app:source", "confidence": "certain"}]
    (route,) = engine.error_trace("source")["paths"]
    assert route["outcome"] == "terminated"
    assert [step["action"] for step in route["steps"]] == ["throw", "caller", "noexcept"]
    assert route["steps"][1]["call_site_id"] == argument["id"]


def test_unevaluated_callback_arguments_do_not_create_references(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    path.write_text(
        """int source() { return 1; }
int invoke(int (*f)()) { return 1; }
int check() noexcept(noexcept(invoke(&source))) {
    decltype(invoke(&source)) x = invoke(&source);
    return x + sizeof(invoke(&source)) + noexcept(invoke(&source));
}
"""
    )
    graph = parse_file(str(path), "cpp")
    assert not graph.parse_diagnostics
    (reference,) = (e for e in graph.edges if e.kind == EdgeKind.REFERENCES)
    assert (reference.source_id, reference.target_id, reference.confidence) == (
        "app:check",
        "app:source",
        EdgeConfidence.INFERRED,
    )
    (site,) = graph.call_sites.values()
    assert (site.caller_id, site.syntax, site.location.start_line) == (
        "app:check",
        "invoke(&source)",
        4,
    )
    assert reference.location is not None
    assert reference.location.start_line == 4
    assert reference.location.end_col == site.arguments[0].location.end_col
    assert site.location.start_col == len("    decltype(invoke(&source)) x = ")


def test_requirements_and_lambda_captures_preserve_only_the_real_side_effect(
    tmp_path: Path,
) -> None:
    path = tmp_path / "app.cpp"
    path.write_text(
        """int source() { throw 1; }
int tick() { static int n = 0; return ++n; }
bool check() { return requires { source(); { source() } noexcept; }; }
int run() {
    auto f = [ok=noexcept(source()), n=tick()] { return n; };
    return sizeof([n=source()]() -> int { throw n; }());
}
"""
    )
    graph = parse_file(str(path), "cpp")
    assert not graph.parse_diagnostics
    assert not QueryEngine.from_graph(graph).callers_of("source")
    assert not graph.nodes["app:run"].exception_events
    (closure,) = (unit for unit in graph.nodes.values() if unit.location.start_line == 6)
    assert dict(closure.attributes)["cpp_unevaluated_creation"] is True
    assert [event.syntax for event in closure.exception_events] == ["throw_statement"]
    assert sorted(
        (s.caller_id, s.location.start_line, s.execution, s.syntax)
        for s in graph.call_sites.values()
    ) == [
        ("app:run", 5, "call", "tick()"),
        ("app:run", 5, "deferred", ""),
    ]


def test_decltype_lambda_keeps_body_calls_but_does_not_create_the_closure(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    path.write_text(
        """int source() { throw 1; }
int use() {
    using F = decltype([] { (void)noexcept(source()); return source(); });
    return F{}();
}
"""
    )
    graph = parse_file(str(path), "cpp")
    assert not graph.parse_diagnostics
    engine = QueryEngine.from_graph(graph)
    (closure,) = (unit for unit in graph.nodes.values() if ".$lambda@" in unit.id)
    assert dict(closure.attributes).get("executable") is not False
    assert [u["id"] for u in engine.callers_of("source")] == [closure.id]
    assert all(
        site.execution == "call" and site.location.start_line == 4
        for site in graph.call_sites.values()
        if site.caller_id == "app:use"
    )
    (site,) = engine.call_sites(closure.id)
    assert site["syntax"] == "source()"
    (use,) = graph.error_evidence[closure.id].uses
    assert use.action == "forward" and use.call.start_col == site["location"]["start_col"]


def test_status_and_branch_evidence_follow_only_evaluated_expressions(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    path.write_text(
        """void abort();
void exit(int);
int source() { throw 1; }
int sink(bool n) { return n; }
bool check() { return noexcept(source()); }
bool test() { return noexcept(source() < 0 ? 1 : 0); }
int size(int x) { return sizeof(x ? x : 0); }
int branch(int x) { return noexcept(abort()) ? x : sizeof(x ? x : 0); }
bool stop() { return noexcept(exit(2)); }
int relay() { return sink(noexcept(source())); }
void run(bool flag) { if (flag) abort(); else exit(2); }
"""
    )
    graph = parse_file(str(path), "cpp")
    assert not graph.parse_diagnostics
    for owner in ("check", "test", "size", "branch", "stop"):
        assert not graph.error_evidence[f"app:{owner}"].uses
        assert not graph.nodes[f"app:{owner}"].exception_events
    for owner in ("size", "test"):
        assert graph.nodes[f"app:{owner}"].branches == ()
        assert graph.nodes[f"app:{owner}"].cyclomatic_complexity == 1
    branch = graph.nodes["app:branch"]
    assert [b.condition for b in branch.branches] == ["noexcept(abort())"]
    assert branch.cyclomatic_complexity == 2
    sites = {site.location: site.syntax for site in graph.call_sites.values()}
    assert sorted(sites.values()) == ["abort()", "exit(2)", "sink(noexcept(source()))"]
    assert [
        (use.action, sites[use.call])
        for owner in ("relay", "run")
        for use in graph.error_evidence[f"app:{owner}"].uses
    ] == [("forward", "sink(noexcept(source()))"), ("discard", "abort()"), ("discard", "exit(2)")]


def test_c_sizeof_vla_bound_still_evaluates_callback_argument(tmp_path: Path) -> None:
    path = tmp_path / "app.c"
    path.write_text(
        """int source(void) { return 1; }
int invoke(int (*f)(void)) { return 2; }
int size(void) { return sizeof(int[invoke(&source)]); }
"""
    )
    graph = parse_file(str(path), "c")
    assert not graph.parse_diagnostics
    assert [
        (e.source_id, e.target_id, e.kind) for e in graph.edges if e.kind != EdgeKind.CONTAINS
    ] == [
        ("app:size", "app:invoke", EdgeKind.CALLS),
        ("app:size", "app:source", EdgeKind.REFERENCES),
    ]


def test_gnu_statement_expression_is_not_a_deferred_lambda_body(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    block = "({ try { if (source()) throw Err(); } catch (...) { return -1; } 4; })"
    path.write_text(
        "struct Err {};\nint source() { throw 1; }\n"
        f"static int run() {{ return {block}; }}\n"
        f"int size() {{ return sizeof({block}); }}\n"
        "int main() { return run() + size(); }\n"
    )
    graph = parse_file(str(path), "cpp", strict=True)
    run, size = graph.nodes["app:run"], graph.nodes["app:size"]
    assert dict(run.attributes)["internal_linkage"] is True
    assert [event.syntax for event in run.exception_events] == ["throw_statement", "catch_clause"]
    assert run.exception_types == (TypeRef("Err"),)
    assert len(run.branches) == 2
    active = graph.error_evidence[run.id]
    assert len(active.returns) == len(active.exits) == 1
    assert [site.syntax for site in graph.call_sites.values() if site.caller_id == run.id] == [
        "source()",
        "Err()",
    ]
    assert not [site for site in graph.call_sites.values() if site.caller_id == size.id]
    assert size.branches == size.exception_events == size.exception_types == ()
    inactive = graph.error_evidence[size.id]
    assert inactive.returns == inactive.exits == inactive.gaps == ()
    assert not QueryEngine.from_graph(graph).error_trace(size.id)["origins"]


@pytest.mark.parametrize(("guard", "enabled"), [("ifdef", "true"), ("ifndef", "false")])
def test_guard_inversion_changes_only_the_evaluated_call_profile(
    tmp_path: Path, guard: str, enabled: str
) -> None:
    path = tmp_path / "app.cpp"
    # The arms share a closing brace, so recovery inspects both source profiles.
    path.write_text(
        "int source() { throw 1; }\nint check(bool flag) {\n"
        f"#{guard} FLAG\n"
        " if (flag) {\n  return source();\n"
        "#else\n if (!flag) {\n  return noexcept(source());\n"
        "#endif\n }\n return 42;\n}\n"
    )
    graph = parse_file(str(path), "cpp")
    assert {d.kind for d in graph.parse_diagnostics} == {"syntax_error", "syntax_recovery"}
    (call,) = (e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert (call.source_id, call.target_id) == ("app:check", "app:source")
    assert call.confidence == EdgeConfidence.UNCERTAIN
    assert json.loads(str(dict(call.attributes)["conditional_profiles"])) == [
        f"defined(FLAG)={enabled}"
    ]
    (site,) = graph.call_sites.values()
    assert (site.syntax, site.location.start_line) == ("source()", 5)
    (path_info,) = QueryEngine.from_graph(graph).error_trace("source")["paths"]
    assert path_info["steps"][1]["call_site_id"] == site.id
    assert path_info["steps"][1]["confidence"] == "uncertain"


def test_nested_calls_do_not_rescan_every_enclosing_expression(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    work = []
    for depth in (32, 128):
        expr = "f(" * depth + "1" + ")" * depth
        path.write_text(
            f"int f(int n) {{ return n; }}\nint g() {{ return noexcept({expr}) + {expr}; }}\n"
        )
        graph, visits = parse_work(path, language="cpp")
        assert not graph.parse_diagnostics
        assert len(graph.call_sites) == depth
        work.append(visits)
    assert work[1] <= 5 * work[0], work


def test_unevaluated_sentinels_and_handlers_are_filtered_independently(tmp_path: Path) -> None:
    path = tmp_path / "app.cpp"
    path.write_text(
        "int sentinel() { return sizeof(({ return -1; 4; })); }\n"
        "int caught() { return sizeof(({ try { throw 1; } catch (...) {} 4; })); }\n"
        "int mixed() { (void) sizeof(({ return -1; 4; })); return -1; }\n"
    )
    graph = parse_file(str(path), "cpp", strict=True)
    sentinel = graph.error_evidence["app:sentinel"]
    assert sentinel.returns == sentinel.gaps == ()
    assert not graph.error_evidence["app:caught"].exits
    mixed = graph.error_evidence["app:mixed"]
    (active,) = mixed.returns
    assert (active.expression, active.location.start_col) == ("-1", 50)
    assert mixed.gaps == ("status_convention_unknown",)
