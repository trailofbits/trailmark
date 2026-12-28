"""Ownership of Go declarations that introduce no identifier."""

from pathlib import Path

import pytest

from trailmark.models import BranchInfo, EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_PACKAGE = """\
package main
var failure error
func first() error { return failure }
func second() error { return failure }
"""
_FIRST = "func init() { if true { first() } }\n"
_SECOND = "func init() { defer second() }\n"
_MAIN = "func main() {}\n"


def test_initializers_own_their_calls_and_failures(tmp_path: Path) -> None:
    path = tmp_path / "startup.go"
    path.write_text(_PACKAGE + _FIRST + _SECOND + _MAIN)
    graph = parse_file(str(path), strict=True)
    first, second = "startup:init@5_0", "startup:init@6_0"
    assert {u.id: u.location for u in graph.nodes.values() if u.name == "init"} == {
        first: SourceLocation(str(path), 5, 5, 0, 35),
        second: SourceLocation(str(path), 6, 6, 0, 30),
    }
    first_call = SourceLocation(str(path), 5, 5, 24, 31)
    second_call = SourceLocation(str(path), 6, 6, 20, 28)
    assert [
        (e.source_id, e.target_id, e.location, e.confidence)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS
    ] == [
        (first, "startup:first", first_call, EdgeConfidence.CERTAIN),
        (second, "startup:second", second_call, EdgeConfidence.CERTAIN),
    ]
    assert [
        (e.source_id, e.target_id)
        for e in graph.edges
        if e.kind == EdgeKind.CONTAINS and e.target_id in {first, second}
    ] == [("startup", first), ("startup", second)]
    assert graph.nodes[first].branches == (
        BranchInfo(SourceLocation(str(path), 5, 5, 14, 33), "true"),
    )
    assert graph.nodes[second].branches == ()

    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    for owner, target, location, action, outcome in (
        (first, "startup:first", first_call, "discard", "discarded"),
        (second, "startup:second", second_call, "defer", "deferred"),
    ):
        assert [(u.call, u.action) for u in graph.error_evidence[owner].uses] == [
            (location, action)
        ]
        assert [u["id"] for u in restored.callees_of(owner)] == [target]
        (site,) = restored.call_sites(owner)
        assert site["caller_id"] == owner
        assert site["bindings"] == [{"target_id": target, "confidence": "certain"}]
        (trace,) = restored.error_trace(target)["paths"]
        assert trace["outcome"] == outcome
        _, caller, use = trace["steps"]
        assert caller["node_id"] == use["node_id"] == owner
        assert caller["call_site_id"] == site["id"]

    path.write_text(_PACKAGE + _FIRST + _SECOND + _MAIN + "func init() { second() }\n")
    changed = QueryEngine.from_graph(parse_file(str(path), strict=True))
    diff = changed.diff_against(restored)
    assert [n["id"] for n in diff["nodes"]["added"]] == ["startup:init@8_0"]
    assert not diff["nodes"]["removed"] and not diff["edges"]["removed"]
    assert {(e["source"], e["target"], e["kind"]) for e in diff["edges"]["added"]} == {
        ("startup", "startup:init@8_0", "contains"),
        ("startup:init@8_0", "startup:second", "calls"),
    }
    (added,) = diff["call_sites"]["added"]
    assert added["caller"]["occurrence"] == 3 and added["syntax"] == "second()"
    assert not diff["call_sites"]["removed"]


def test_moving_an_initializer_preserves_its_callee(tmp_path: Path) -> None:
    path = tmp_path / "startup.go"
    path.write_text(_PACKAGE + _SECOND + _FIRST + _MAIN)
    reordered = QueryEngine.from_directory(str(tmp_path), "go", strict=True)
    assert [u["id"] for u in reordered.callers_of("startup:first")] == ["startup:init@6_0"]
    assert [u["id"] for u in reordered.callers_of("startup:second")] == ["startup:init@5_0"]

    path.write_text(_PACKAGE + _FIRST + _MAIN)
    (tmp_path / "other.go").write_text("package main\n" + _SECOND)
    split = QueryEngine.from_directory(str(tmp_path), "go", strict=True)
    assert [tag["node_id"] for tag in split.attack_surface()] == ["startup:main"]
    for owner, target, confidence in (
        ("startup:init", "startup:first", "certain"),
        ("other:init", "startup:second", "inferred"),
    ):
        (site,) = split.call_sites(owner)
        assert site["bindings"] == [{"target_id": target, "confidence": confidence}]
        assert [u["id"] for u in split.callers_of(target)] == [owner]


def test_init_does_not_bind_bare_calls_or_hide_receiver_methods(tmp_path: Path) -> None:
    (tmp_path / "startup.go").write_text(
        "package demo\nfunc init() {}\ntype T struct{}\n"
        "func (t T) init() {}\nfunc (t T) run() { t.init() }\n"
        "func local(init func()) { init() }\nfunc (t T) _() {}\nfunc (t T) unknown() { t._() }\n"
    )
    # Without a local binding these calls are ill-typed, but syntactically valid.
    (tmp_path / "other.go").write_text(
        "package demo\nfunc unresolved() { init(); _() }\nfunc _() {}\n"
    )
    graph = parse_directory(str(tmp_path), "go", strict=True)
    assert graph.nodes["startup:T.init"].kind == NodeKind.METHOD
    engine = QueryEngine.from_graph(graph)
    assert engine.callers_of("startup:init") == []
    assert engine.callers_of("other:_") == []
    (site,) = engine.call_sites("startup:T.run")
    assert site["bindings"] == [{"target_id": "startup:T.init", "confidence": "inferred"}]
    for caller, count in (("startup:local", 1), ("other:unresolved", 2), ("startup:T.unknown", 1)):
        edges = [e for e in graph.edges if e.source_id == caller and e.kind == EdgeKind.CALLS]
        assert len(edges) == count
        assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in edges)
        assert all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in edges)


def test_blank_functions_and_methods_on_the_same_line(tmp_path: Path) -> None:
    path = tmp_path / "blank.go"
    path.write_text(
        _PACKAGE + "type T struct{}\n"
        "func _() { first() }; type _ struct{}; func _() { second() }\n"
        "func (t T) _() { first() }; func (t T) _() { second() }\n"
    )
    graph = parse_file(str(path), strict=True)
    assert graph.nodes["blank:_"].kind == NodeKind.STRUCT
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        ("blank:_@6_0", "blank:first"),
        ("blank:_@6_39", "blank:second"),
        ("blank:T._@7_0", "blank:first"),
        ("blank:T._@7_28", "blank:second"),
    ]
