"""Conditional Java cleanup, exception priority and ordinary call boundaries."""

from dataclasses import asdict
from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_resource_reference_keeps_explicit_close_separate(tmp_path: Path) -> None:
    path = tmp_path / "R.java"
    path.write_text("""\
class R implements AutoCloseable {
    public void close() { throw new IllegalStateException(); }
    static void autoClose() { try (R r = new R()) {} }
    static void direct() { new R().close(); }
}
""")
    graph = parse_file(str(path), strict=True)
    (ref,) = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert (ref.source_id, ref.target_id) == ("R:R.autoClose", "R:R.close")
    assert ref.confidence == EdgeConfidence.UNCERTAIN
    assert ref.location == SourceLocation(str(path), 3, 3, 35, 48)
    assert dict(ref.attributes) == {
        "reference_context": "java_resource_close",
        "resource": "r",
        "close_order": 0,
    }
    engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    assert engine.paths_between(ref.source_id, ref.target_id) == []
    assert [s["syntax"] for s in engine.call_sites(ref.source_id)] == ["new R()"]
    assert engine.callers_of(ref.target_id) == []
    (read,) = engine.caller_inventory(ref.target_id)["references"]
    assert read["source_id"] == ref.source_id
    assert read["location"] == asdict(ref.location)
    (explicit,) = [s for s in engine.call_sites("R:R.direct") if s["syntax"] == "new R().close()"]
    (binding,) = explicit["bindings"]
    assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY
    assert explicit["location"] == asdict(SourceLocation(str(path), 4, 4, 27, 42))
    trace = engine.error_trace(ref.source_id)
    (origin,) = trace["origins"]
    assert origin["node_id"] == ref.source_id
    assert origin["location"] == read["location"]
    assert origin["confidence"] == "uncertain"
    assert origin["action"] == "resource_close"
    assert origin["expression"] == "r"
    assert origin["error_type"] == "IllegalStateException"
    assert origin["call_site_id"] is None
    assert [p["outcome"] for p in trace["paths"]] == ["graph_boundary"]
    assert engine.error_trace(ref.target_id)["origins"][0]["action"] == "throw"


_HANDLES = """\
class A implements AutoCloseable {
    public void close() { throw new NullPointerException(); }
}
class B implements AutoCloseable {
    public void close() { throw new IllegalStateException(); }
}
"""


@pytest.mark.parametrize("body", ["", "return;", "throw new IllegalArgumentException();"])
def test_reverse_closing_preserves_the_primary_error(tmp_path: Path, body: str) -> None:
    path = tmp_path / "Case.java"
    path.write_text(
        _HANDLES
        + """\
class Case {
    static void run() {
        try (A a = new A(); var b = new B()) { BODY }
        catch (IllegalStateException first) { return; }
        catch (IllegalArgumentException second) {}
        finally { cleanup(); }
    }
    static void cleanup() {}
}
""".replace("BODY", body)
    )
    graph = parse_file(str(path), strict=True)
    refs = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert [
        (e.target_id, dict(e.attributes)["resource"], dict(e.attributes)["close_order"], e.location)
        for e in refs
    ] == [
        ("Case:B.close", "b", 0, SourceLocation(str(path), 9, 9, 28, 43)),
        ("Case:A.close", "a", 1, SourceLocation(str(path), 9, 9, 13, 26)),
    ]
    trace = QueryEngine.from_graph(graph).error_trace("Case:Case.run")
    assert trace["gaps"] == []
    (pathway,) = [p for p in trace["paths"] if p["outcome"] != "suppressed"]
    suppressed = [
        p["steps"][0]["expression"] for p in trace["paths"] if p["outcome"] == "suppressed"
    ]
    steps = pathway["steps"]
    if body.startswith("throw"):
        assert pathway["outcome"] == "caught"
        assert suppressed == ["a", "b"]
        assert [s["action"] for s in steps] == [
            "throw",
            "possible_suppressed_close",
            "possible_suppressed_close",
            "catch",
            "finally",
        ]
        assert steps[3]["expression"] == "catch (IllegalArgumentException second)"
        assert steps[3]["error_type"] == "IllegalArgumentException"
        assert (steps[1]["expression"], steps[1]["error_type"]) == ("b", "IllegalStateException")
    else:
        assert pathway["outcome"] == "returned"
        assert suppressed == ["a"]
        assert [s["action"] for s in steps] == [
            "resource_close",
            "possible_suppressed_close",
            "catch",
            "return",
            "finally",
        ]
        assert steps[2]["expression"] == "catch (IllegalStateException first)"
        assert steps[2]["error_type"] == "IllegalStateException"
        assert (steps[0]["expression"], steps[0]["error_type"]) == ("b", "IllegalStateException")
    assert [(s["expression"], s["error_type"]) for s in steps if s["action"].endswith("_close")][
        -1
    ] == ("a", "NullPointerException")
    assert steps[-1]["location"]["start_line"] == 12


def test_failed_initializer_only_closes_earlier_resources(tmp_path: Path) -> None:
    (tmp_path / "Case.java").write_text(
        _HANDLES
        + """\
class Case {
    static A broken() { throw new IllegalArgumentException(); }
    static void run() {
        try (A prior = new A(); A failed = broken(); B later = new B()) {}
        catch (IllegalArgumentException expected) {}
        finally { cleanup(); }
    }
    static void cleanup() {}
}
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), "java", strict=True)
    trace = engine.error_trace("Case:Case.broken")
    (route,) = trace["paths"]
    assert route["outcome"] == "caught"
    assert [s["action"] for s in route["steps"]] == [
        "throw",
        "caller",
        "possible_suppressed_close",
        "catch",
        "finally",
    ]
    prior = route["steps"][2]
    assert prior["node_id"] == "Case:Case.run"
    assert prior["confidence"] == "uncertain"
    assert prior["call_site_id"] is None
    assert (prior["expression"], prior["error_type"]) == ("prior", "NullPointerException")
    assert route["steps"][3]["error_type"] == "IllegalArgumentException"


def test_throw_inside_catch_skips_resource_cleanup_and_siblings(tmp_path: Path) -> None:
    (tmp_path / "Case.java").write_text(
        _HANDLES
        + """\
class Case {
    static void run() {
        try (A a = new A()) { throw new IllegalArgumentException(); }
        catch (IllegalArgumentException e) { throw new Error(); }
        catch (Error sibling) {}
        finally { cleanup(); }
    }
    static void cleanup() {}
}
"""
    )
    trace = QueryEngine.from_directory(str(tmp_path), "java", strict=True).error_trace(
        "Case:Case.run"
    )
    secondary, body, handler = trace["paths"]
    assert secondary["outcome"] == "suppressed"
    assert body["outcome"] == handler["outcome"] == "graph_boundary"
    assert [s["action"] for s in body["steps"]] == [
        "throw",
        "possible_suppressed_close",
        "catch",
        "replace",
        "finally",
    ]
    assert [s["action"] for s in handler["steps"]] == ["throw", "finally"]
    assert handler["steps"][-1]["error_type"] == "Error"


def test_moving_the_implementation_and_using_a_factory(tmp_path: Path) -> None:
    path = tmp_path / "Use.java"
    implementation = """\
import java.io.IOException;
class R implements java.lang.AutoCloseable {
    public void close(int n) {}
    public void close() throws IOException { throw new IOException(); }
}
"""
    use = """\
class Use {
    static void run() {
        try (AutoCloseable x = new R()) {}
        catch (java.io.IOException e) {}
        catch (Exception e) {}
    }
    static R acquire() { return new R(); }
}
"""
    path.write_text(implementation + use)
    local = QueryEngine.from_directory(str(tmp_path), "java", strict=True)
    assert local.caller_inventory("Use:R.close@3_4")["references"] == []
    (before,) = local.caller_inventory("Use:R.close@4_4")["references"]
    assert before["source_id"] == "Use:Use.run"

    (tmp_path / "R.java").write_text(
        "package impl;\n" + implementation.replace("class R", "public class R")
    )
    moved = "package client;\nimport impl.R;\n" + use
    path.write_text(moved)
    cross_file = QueryEngine.from_directory(str(tmp_path), "auto", strict=True)
    (after,) = cross_file.caller_inventory("R:R.close@5_4")["references"]
    assert after["source_id"] == before["source_id"]
    assert after["attributes"] == before["attributes"]
    (route,) = cross_file.error_trace("Use:Use.run")["paths"]
    assert route["outcome"] == "caught"
    assert route["steps"][0]["error_type"] == "java.io.IOException"
    assert route["steps"][-1]["expression"] == "catch (java.io.IOException e)"

    path.write_text(moved.replace("x = new R()", "x = acquire()"))
    factory = QueryEngine.from_directory(str(tmp_path), "java", strict=True)
    assert factory.caller_inventory("R:R.close@5_4")["references"] == []
    assert factory.error_trace("Use:Use.run")["gaps"] == ["unknown_resource_close_target"]
    assert any(
        edge["kind"] == "references" and edge["target"] == after["target_id"]
        for edge in factory.diff_against(cross_file)["edges"]["removed"]
    )


@pytest.mark.parametrize(
    ("resource", "name"),
    [
        ("existing", "existing"),
        ("AutoCloseable stream = new java.io.ByteArrayInputStream(data)", "stream"),
        ("B child = new B() { public void close() {} }", "child"),
    ],
)
def test_unknown_resource_is_a_located_gap_without_a_call(
    tmp_path: Path, resource: str, name: str
) -> None:
    path = tmp_path / "Case.java"
    path.write_text(
        _HANDLES
        + f"""\
class Use {{
    static void run(AutoCloseable existing, byte[] data) throws Exception {{
        try ({resource}) {{}}
    }}
}}
"""
    )
    graph = parse_file(str(path), strict=True)
    assert not [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    engine = QueryEngine.from_graph(graph)
    owner = "Case:Use.run"
    initializer = resource.partition(" = ")[2]
    calls = [s["syntax"] for s in engine.call_sites(owner) if s["execution"] == "call"]
    assert calls == ([initializer] if initializer else [])
    trace = engine.error_trace(owner)
    assert trace["gaps"] == ["unknown_resource_close_target"]
    (origin,) = trace["origins"]
    assert origin["node_id"] == owner
    assert origin["location"] == asdict(SourceLocation(str(path), 9, 9, 13, 13 + len(resource)))
    assert origin["expression"] == name
    assert origin["error_type"] is None
    assert origin["confidence"] == "uncertain"
    assert origin["call_site_id"] is None
    assert [p["outcome"] for p in trace["paths"]] == ["unknown_resource_close_target"]


def test_null_empty_and_unknown_effect(tmp_path: Path) -> None:
    path = tmp_path / "Case.java"
    path.write_text("""\
class Empty implements AutoCloseable { public void close() {} }
class Conditional implements AutoCloseable {
    boolean bad;
    public void close() { if (bad) throw new IllegalStateException(); }
}
class Case {
    void nothing() { try (Conditional n = null) {} }
    void empty() { try (Empty e = new Empty()) {} }
    void conditional() { try (Conditional c = new Conditional()) {} }
}
""")
    graph = parse_file(str(path), strict=True)
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.REFERENCES] == [
        ("Case:Case.empty", "Case:Empty.close"),
        ("Case:Case.conditional", "Case:Conditional.close"),
    ]
    engine = QueryEngine.from_graph(graph)
    for method in ("nothing", "empty"):
        trace = engine.error_trace(f"Case:Case.{method}")
        assert trace["origins"] == trace["paths"] == trace["gaps"] == []
    trace = engine.error_trace("Case:Case.conditional")
    assert trace["gaps"] == ["unknown_resource_close_effect"]
    assert trace["origins"][0]["error_type"] is None


def test_unnamed_resource_keeps_its_lambda_owner(tmp_path: Path) -> None:
    path = tmp_path / "Case.java"
    path.write_text(
        _HANDLES
        + """\
class Case {
    static Runnable make() { return () -> { try (var _ = new A()) {} }; }
}
"""
    )
    graph = parse_file(str(path), strict=True)
    (ref,) = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert ref.source_id == "Case:Case.make.$lambda@8_36"
    assert ref.target_id == "Case:A.close"
    assert dict(ref.attributes)["resource"] == "_"
    engine = QueryEngine.from_graph(graph)
    assert engine.error_trace("Case:Case.make")["origins"] == []
    assert engine.error_trace(ref.source_id)["origins"][0]["action"] == "resource_close"


def test_member_class_shadows_only_inside_its_enclosing_class(tmp_path: Path) -> None:
    path = tmp_path / "Case.java"
    path.write_text(
        _HANDLES
        + """\
class Case {
    static class A implements AutoCloseable {
        public void close() { throw new IllegalStateException(); }
    }
    void inner() { try (A a = new A()) {} }
}
class Other {
    void outer() { try (A a = new A()) {} }
}
"""
    )
    graph = parse_file(str(path), strict=True)
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.REFERENCES] == [
        ("Case:Case.inner", "Case:Case.A.close"),
        ("Case:Other.outer", "Case:A.close"),
    ]
    engine = QueryEngine.from_graph(graph)
    assert (
        engine.error_trace("Case:Case.inner")["origins"][0]["error_type"] == "IllegalStateException"
    )
    assert (
        engine.error_trace("Case:Other.outer")["origins"][0]["error_type"] == "NullPointerException"
    )
