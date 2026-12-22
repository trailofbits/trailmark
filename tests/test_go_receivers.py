from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_receivers_resolve_within_the_directory_and_package(tmp_path: Path) -> None:
    (tmp_path / "types.go").write_text(
        "package demo\ntype Server struct{}\ntype Counter int\n"
        "func (Counter) Value() int { return 1 }\nfunc (s *Server) Gate() {}\n"
    )
    (tmp_path / "handler.go").write_text("package demo\nfunc (s *Server) Handle() { s.Gate() }\n")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "types.go").write_text("package demo\ntype Server struct{}\n")
    graph = parse_directory(str(tmp_path), "go")
    assert graph.nodes["types:Counter"].kind == NodeKind.TYPE
    ownership = {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    assert ("types:Server", "handler:Server.Handle") in ownership
    assert ("types:Counter", "types:Counter.Value") in ownership
    assert all(e.source_id in graph.nodes and e.target_id in graph.nodes for e in graph.edges)
    (site,) = QueryEngine.from_graph(graph).call_sites("handler:Server.Handle")
    assert site["bindings"] == [{"target_id": "types:Server.Gate", "confidence": "inferred"}]


def test_duplicate_package_types_remain_ambiguous(tmp_path: Path) -> None:
    for filename in ("one.go", "two.go"):
        (tmp_path / filename).write_text("package demo\ntype Server struct{}\n")
    (tmp_path / "handler.go").write_text("package demo\nfunc (s *Server) Handle() {}\n")
    graph = parse_directory(str(tmp_path), "go")
    edge = next(e for e in graph.edges if e.target_id == "handler:Server.Handle")
    assert edge.source_id not in graph.nodes
    assert dict(edge.attributes)["unresolved_reason"] == "ambiguous_go_receiver"


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "inside",
    [
        "{ s := other; s.Gate() }",
        "{ var s Other; s.Gate() }",
        "if s := other; true { s.Gate() }",
        "for _, s := range items { s.Gate() }",
        "switch s := value.(type) { case Other: s.Gate() }",
        "select { case s := <-messages: s.Gate() }",
        "func(s Other) { s.Gate() }(other)",
        "other.Gate()",
        "s.child.Gate()",
    ],
)
def test_receiver_calls_require_the_original_parameter(tmp_path: Path, inside: str) -> None:
    (tmp_path / "server.go").write_text(
        "package demo\ntype Server struct { child Other }\ntype Other struct {}\n"
        "func (s Server) Gate() {}\nfunc (o Other) Gate() {}\n"
        "func (s *Server) Handle(other Other, items []Other, value any, messages chan Other) {\n"
        f" s.Gate()\n {inside}\n s.Gate()\n}}\n"
    )
    graph = parse_directory(str(tmp_path), "go", strict=True)
    before, nested, after = QueryEngine.from_graph(graph).call_sites("server:Server.Handle")
    assert (
        before["bindings"]
        == after["bindings"]
        == [{"target_id": "server:Server.Gate", "confidence": "inferred"}]
    )
    assert nested["bindings"][0]["target_id"].startswith("proxy.")


@pytest.mark.parametrize("duplicate", ["type Server struct{}", "func (s Server) Gate() {}"])
def test_directory_ambiguity_revokes_local_receiver_match(tmp_path: Path, duplicate: str) -> None:
    (tmp_path / "server.go").write_text(
        "package demo\ntype Server struct{}\nfunc (s Server) Gate() {}\n"
        "func (s *Server) Handle() { s.Gate() }\n"
    )
    (tmp_path / "other.go").write_text(f"package demo\n{duplicate}\n")
    graph = parse_directory(str(tmp_path), "go")
    (site,) = QueryEngine.from_graph(graph).call_sites("server:Server.Handle")
    assert site["bindings"][0]["target_id"].startswith("proxy.")
