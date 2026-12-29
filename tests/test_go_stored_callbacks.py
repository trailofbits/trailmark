"""A stored Go function literal owns its body even if nobody calls it."""

from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_appended_literals_own_each_loop_body(tmp_path: Path) -> None:
    path = tmp_path / "tasks.go"
    path.write_text("""\
package tasks
func leaf(n int) int { return n }
func build() []func() int {
 var fs []func() int
 for i := 0; i < 2; i++ {
  fs = append(fs, func() int { if i < 0 { panic(i) }; return leaf(i) })
 }
 var j int
 for j = 0; j < 2; j++ {
  fs = append(fs, func() int { return leaf(j) })
 }
 return fs
}
""")
    graph = parse_file(str(path), strict=True)
    first, second = "tasks:build.$lambda@6_18", "tasks:build.$lambda@10_18"
    assert [u.id for u in graph.nodes.values() if u.name.startswith("$lambda")] == [first, second]
    assert [
        (e.source_id, e.location, e.confidence)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.target_id == "tasks:leaf"
    ] == [
        (first, SourceLocation(str(path), 6, 6, 61, 68), EdgeConfidence.CERTAIN),
        (second, SourceLocation(str(path), 10, 10, 38, 45), EdgeConfidence.CERTAIN),
    ]
    build = graph.nodes["tasks:build"]
    assert [b.location.start_line for b in build.branches] == [5, 9]
    assert [b.condition for b in graph.nodes[first].branches] == ["i < 0"]
    assert not graph.nodes[second].branches
    assert [e.expression for e in graph.nodes[first].exception_events] == ["panic(i)"]
    assert not build.exception_events and not graph.nodes[second].exception_events

    engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    sites = engine.call_sites(build.id)
    assert [s["syntax"].split("(")[0] for s in sites if s["execution"] == "call"] == [
        "append",
        "append",
    ]
    deferred = [s for s in sites if s["execution"] == "deferred"]
    assert [s["bindings"] for s in deferred] == [
        [{"target_id": first, "confidence": "uncertain"}],
        [{"target_id": second, "confidence": "uncertain"}],
    ]
    for owner, operand in ((first, "i"), (second, "j")):
        (site,) = [s for s in engine.call_sites(owner) if s["syntax"].startswith("leaf(")]
        assert site["arguments"][0]["expression"] == operand
        assert site["bindings"] == [{"target_id": "tasks:leaf", "confidence": "certain"}]
    (trace,) = engine.error_trace(first)["paths"]
    assert trace["outcome"] == "unknown_execution"
    assert trace["steps"][-1]["call_site_id"] == deferred[0]["id"]
    assert not engine.error_trace(build.id)["origins"]


def test_appending_a_literal_or_its_result_changes_the_caller(tmp_path: Path) -> None:
    def variant(element_type: str, argument: str) -> QueryEngine:
        (tmp_path / "tasks.go").write_text(
            "package tasks\nfunc leaf() int { return 1 }\nfunc build() {\n"
            f" var fs []{element_type}\n fs = append(fs, {argument})\n}}\n"
        )
        return QueryEngine.from_directory(str(tmp_path), "go", strict=True)

    literal = "(func() int { return leaf() })"
    stored = variant("func() int", literal)
    invoked = variant("int", literal + "()")
    owner = "tasks:build.$lambda@5_18"
    assert [n["id"] for n in stored.callers_of("tasks:leaf")] == [owner]
    assert [n["id"] for n in invoked.callers_of("tasks:leaf")] == ["tasks:build"]
    assert all(s["execution"] == "call" for s in invoked.call_sites("tasks:build"))
    changes = invoked.diff_against(stored)
    assert [n["id"] for n in changes["nodes"]["removed"]] == [owner]
    assert [(e["source"], e["target"]) for e in changes["edges"]["added"]] == [
        ("tasks:build", "tasks:leaf")
    ]


@pytest.mark.parametrize(
    "storage",
    [
        "var f = LITERAL; fs = append(fs, f)",
        "f := LITERAL; fs = append(fs, f)",
        "var f func(); f = LITERAL; fs = append(fs, f)",
        "fs = append(fs, []func(){LITERAL}...)",
        "fs = (append)(fs, LITERAL)",
    ],
)
def test_storage_preserves_error_result_ownership(tmp_path: Path, storage: str) -> None:
    statement = storage.replace("LITERAL", "func() { fail() }")
    (tmp_path / "tasks.go").write_text(
        "package tasks\nvar failure error\nfunc fail() error { return failure }\n"
        f"func build() {{ var fs []func(); {statement} }}\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path), "go", strict=True)
    (caller,) = engine.callers_of("tasks:fail")
    assert caller["id"].startswith("tasks:build.$lambda@4_")
    (site,) = engine.call_sites(caller["id"])
    assert site["syntax"] == "fail()"
    (trace,) = engine.error_trace("tasks:fail")["paths"]
    assert trace["outcome"] == "discarded"
    _, call, use = trace["steps"]
    assert call["call_site_id"] == site["id"]
    assert call["node_id"] == use["node_id"] == caller["id"]


def test_shadowed_append_and_captured_receiver(tmp_path: Path) -> None:
    (tmp_path / "types.go").write_text("""\
package tasks
type Worker struct{}
type Other struct{}
func (Worker) Run() {}
func (Other) Run() {}
""")
    (tmp_path / "tasks.go").write_text("""\
package tasks
func (w Worker) build(append func([]func(), func()) []func()) {
 var fs []func()
 fs = append(fs, func() { w.Run() })
 fs = append(fs, func() { w := Other{}; w.Run() })
}
""")
    graph = parse_directory(str(tmp_path), "go", strict=True)
    build = "tasks:Worker.build"
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == build]
    assert len(calls) == 4
    assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in calls)
    assert sum(bool(dict(e.attributes).get("binding_blocked")) for e in calls) == 2
    engine = QueryEngine.from_graph(graph)
    (captured,) = engine.call_sites(f"{build}.$lambda@4_17")
    assert captured["bindings"] == [{"target_id": "types:Worker.Run", "confidence": "inferred"}]
    (shadowed,) = engine.call_sites(f"{build}.$lambda@5_17")
    (binding,) = shadowed["bindings"]
    assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY


def test_stored_recover_does_not_intercept_the_creators_panic(tmp_path: Path) -> None:
    (tmp_path / "tasks.go").write_text("""\
package tasks
var saved = func() {
 var fs []func()
 fs = append(fs, func() { recover() }, func() { panic(1) })
 panic(2)
}
func direct() { defer func() { recover() }(); panic(2) }
""")
    engine = QueryEngine.from_directory(str(tmp_path), "go", strict=True)
    saved = "tasks:$lambda@2_12"
    assert engine.callers_of(saved) == []
    for column, syntax in ((17, "recover()"), (39, "panic(1)")):
        (site,) = engine.call_sites(f"{saved}.$lambda@4_{column}")
        assert site["syntax"] == syntax
    (failure,) = engine.error_trace(saved)["paths"]
    assert failure["outcome"] == "panic"
    assert failure["steps"][0]["expression"] == "panic(2)"
    assert "recovered" in {p["outcome"] for p in engine.error_trace("tasks:direct")["paths"]}
