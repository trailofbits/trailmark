"""Union membership and named scalars in GraphQL schemas."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory, parse_file


@pytest.mark.mutation_fast
def test_union_members_and_named_scalars(tmp_path: Path) -> None:
    source = tmp_path / "schema.graphql"
    source.write_text(
        "type Query { results: [SearchResult!]! }\n"
        "union SearchResult = Issue | PullRequest\n"
        "type Issue { createdAt: DateTime! }\n"
        "type PullRequest { id: ID! }\n"
        "scalar DateTime\n"
    )
    graph = parse_file(str(source))

    assert graph.nodes["schema:SearchResult"].kind == NodeKind.TYPE
    assert graph.nodes["schema:DateTime"].kind == NodeKind.TYPE
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.TYPE_USES} == {
        ("schema:Query.results", "schema:SearchResult"),
        ("schema:SearchResult", "schema:Issue"),
        ("schema:SearchResult", "schema:PullRequest"),
        ("schema:Issue.createdAt", "schema:DateTime"),
    }
    assert not any(e.kind == EdgeKind.CALLS for e in graph.edges)


@pytest.mark.mutation_fast
def test_union_extension_links_unique_objects_at_member_locations(tmp_path: Path) -> None:
    (tmp_path / "schema.graphql").write_text(
        "union Result = Issue | PullRequest\ntype PullRequest { id: ID! }\n"
    )
    (tmp_path / "members.graphql").write_text(
        "type Issue { id: ID! }\ntype Repository { name: String }\n"
        "extend union Result = Repository\n"
    )
    graph = parse_directory(str(tmp_path), language="graphql")

    assert "members:Result" not in graph.nodes
    assert {
        (e.target_id, Path(e.location.file_path).name, e.location.start_line, e.location.start_col)
        for e in graph.edges
        if e.source_id == "schema:Result" and e.kind == EdgeKind.TYPE_USES and e.location
    } == {
        ("members:Issue", "schema.graphql", 1, 15),
        ("schema:PullRequest", "schema.graphql", 1, 23),
        ("members:Repository", "members.graphql", 3, 22),
    }


@pytest.mark.mutation_fast
def test_union_members_skip_ambiguous_missing_and_non_object_types(tmp_path: Path) -> None:
    (tmp_path / "schema.graphql").write_text(
        "union Result = Item | DateTime | Named | Filter | Kind | Missing\n"
        "type Item { id: ID! }\n"
        "scalar DateTime\n"
        "interface Named { name: String }\n"
        "input Filter { key: String }\n"
        "enum Kind { A }\n"
    )
    (tmp_path / "other.graphql").write_text("type Item { name: String }\n")
    graph = parse_directory(str(tmp_path), language="graphql")
    assert "schema:Result" in graph.nodes
    assert not any(e.source_id == "schema:Result" for e in graph.edges)
