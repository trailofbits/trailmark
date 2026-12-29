"""GraphQL type syntax, input constraints and schema-only result evidence."""

from pathlib import Path

import pytest

from tests.contract_helpers import source_slice
from trailmark.analysis._reference_literals import reference_literals
from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, TypeRef
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _dependencies(graph: CodeGraph) -> list[tuple[str, str, EdgeConfidence]]:
    assert not any(edge.kind == EdgeKind.CALLS for edge in graph.edges)
    return sorted(
        (edge.source_id, edge.target_id, edge.confidence)
        for edge in graph.edges
        if edge.kind == EdgeKind.TYPE_USES
    )


@pytest.mark.parametrize(
    ("spelling", "layers"),
    [
        ("[Thing # Decoy! ]\n ]", ["[Thing]", "Thing"]),
        ("[Thing,]", ["[Thing]", "Thing"]),
        ("[\ufeffThing]", ["[Thing]", "Thing"]),
        ("[Thing, # !\n ! ]", ["[Thing!]", "Thing!", "Thing"]),
        ("[Thing] # ]!\n ,!", ["[Thing]!", "[Thing]", "Thing"]),
        ("[,[ # !\nThing, ] , ! ]", ["[[Thing]!]", "[Thing]!", "[Thing]", "Thing"]),
    ],
)
def test_ignored_tokens_preserve_result_contract_and_leaf(
    tmp_path: Path, spelling: str, layers: list[str]
) -> None:
    path = tmp_path / "schema.graphqls"
    owner = "schema:Query.items"
    for result in (layers[0], spelling):
        field = f"items(n: Int!): {result}"
        path.write_text(
            f"type Query {{ {field} other: String }}\n"
            "type Thing { id: ID }\ntype Decoy { value: String }\n"
        )
        graph = parse_file(str(path), strict=True)
        assert _dependencies(graph) == [(owner, "schema:Thing", EdgeConfidence.CERTAIN)]
        query = QueryEngine.from_graph(graph)
        assert [t["name"] for t in query.type_references(owner)] == ["Int!", "Int", *layers]
        trace = query.error_trace(owner)
        assert trace["gaps"] == ["schema_only"]
        expected = "!" in layers[0]
        assert [
            (o["node_id"], o["action"], o["expression"], o["confidence"]) for o in trace["origins"]
        ] == ([(owner, "non_null", layers[0], "certain")] if expected else [])
        assert [p["outcome"] for p in trace["paths"]] == (["schema_contract"] if expected else [])
        assert query.error_trace("schema:Query.other")["origins"] == []
        loc = graph.nodes[owner].location
        last = field.splitlines()[-1]
        assert (loc.start_line, loc.start_col) == (1, 13)
        assert (loc.end_line, loc.end_col) == (
            len(field.splitlines()),
            (13 if "\n" not in field else 0) + len(last.encode()),
        )
        restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
        assert restored.error_trace(owner) == trace
        assert restored.type_references(owner) == query.type_references(owner)


def test_moving_non_null_marker_changes_the_right_wrapper(tmp_path: Path) -> None:
    source = tmp_path / "schema.gql"
    queries = []
    owner = "schema:Query.items"
    for spelling, canonical in [("[Thing, !]", "[Thing!]"), ("[Thing,] !", "[Thing]!")]:
        source.write_text(f"type Query {{ items: {spelling} }}\ntype Thing {{ name: String }}")
        query = QueryEngine.from_directory(str(tmp_path), language="graphql", strict=True)
        assert [o["expression"] for o in query.error_trace(owner)["origins"]] == [canonical]
        queries.append(query)
    delta = queries[1].diff_against(queries[0])
    (change,) = delta["nodes"]["modified"]
    assert change["id"] == owner
    result = change["changes"]["return_type"]
    assert result["before"]["generic_args"][0]["name"] == "Thing!"
    assert result["after"]["generic_args"][0]["name"] == "[Thing]"
    assert not any(delta["edges"].values())


@pytest.mark.parametrize("extension", [False, True])
def test_input_and_output_fields_keep_types_but_only_results_emit_origins(
    tmp_path: Path, *, extension: bool
) -> None:
    path = tmp_path / "schema.graphql"
    path.write_text(
        "scalar Marker\n"
        "type Query { items(filters: [Filter!]!): [Thing] }\n"
        "input Filter { keep: ID }\ntype Thing { keep: ID }\n"
    )
    extra = "extend input Filter { keys: [Marker!]! }\nextend type Thing { keys: [Marker!]! }\n"
    if extension:
        (tmp_path / "extra.graphql").write_text(extra)
    else:
        path.write_text(path.read_text().replace("keep: ID", "keep: ID keys: [Marker!]!"))
    graph = parse_directory(str(tmp_path), "graphql", strict=True)
    inp, out = "schema:Filter.keys", "schema:Thing.keys"
    assert _dependencies(graph) == [
        (inp, "schema:Marker", EdgeConfidence.CERTAIN),
        ("schema:Query.items", "schema:Filter", EdgeConfidence.CERTAIN),
        ("schema:Query.items", "schema:Thing", EdgeConfidence.CERTAIN),
        (out, "schema:Marker", EdgeConfidence.CERTAIN),
    ]
    assert dict(graph.nodes[out].attributes)["schema_role"] == "field"
    assert graph.nodes[inp].return_type == graph.nodes[out].return_type
    query = QueryEngine.from_graph(graph)
    assert query.type_references(inp) == query.type_references(out)
    assert query.error_trace(inp)["origins"] == []
    assert dict(graph.nodes[inp].attributes)["schema_role"] == "input_field"
    assert query.error_trace("schema:Query.items")["origins"] == []
    (origin,) = query.error_trace(out)["origins"]
    assert (origin["node_id"], origin["expression"]) == (out, "[Marker!]!")
    assert Path(origin["location"]["file_path"]).name == (
        "extra.graphql" if extension else path.name
    )


def test_argument_comments_are_ignored_and_default_literal_is_verbatim(tmp_path: Path) -> None:
    path = tmp_path / "schema.graphql"
    path.write_text(
        'type Query { items(ids: [Marker # !\n, ] = ["keep#!,"]): String }\nscalar Marker'
    )
    graph = parse_file(str(path), strict=True)
    owner = "schema:Query.items"
    (param,) = graph.nodes[owner].parameters
    assert param.type_ref == TypeRef("[Marker]", generic_args=(TypeRef("Marker"),))
    assert param.default == '["keep#!,"]'
    assert _dependencies(graph) == [(owner, "schema:Marker", EdgeConfidence.CERTAIN)]


def test_incomplete_type_does_not_create_a_result_contract(tmp_path: Path) -> None:
    path = tmp_path / "schema.graphql"
    path.write_text("type Query { broken: [Thing!!] valid: Thing! }\ntype Thing { id: ID }")
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert graph.nodes["schema:Query.broken"].return_type is None
    assert _dependencies(graph) == [("schema:Query.valid", "schema:Thing", EdgeConfidence.CERTAIN)]
    query = QueryEngine.from_graph(graph)
    assert query.error_trace("schema:Query.broken")["origins"] == []
    assert [o["expression"] for o in query.error_trace("schema:Query.valid")["origins"]] == [
        "Thing!"
    ]


@pytest.mark.parametrize(
    ("token", "value"),
    [('"#key"', "#key"), ('"""#key"""', "#key"), (r'"  #\u0041"', "  #A")],
)
def test_hash_in_a_literal_is_data(tmp_path: Path, token: str, value: str) -> None:
    path = tmp_path / "schema.graphql"
    prefix = "type Query { item(id: String = "
    path.write_text(f'# "#ignored"\n{prefix}{token}): String }}\n')
    graph = parse_file(str(path), strict=True)
    (param,) = graph.nodes["schema:Query.item"].parameters
    assert param.default == token
    (ref,) = reference_literals(str(path))
    assert ref.value == value
    assert (ref.location.start_line, ref.location.start_col, ref.location.end_col) == (
        2,
        len(prefix),
        len(prefix + token),
    )


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_graphql_comment_terminators_preserve_source_slices(tmp_path: Path, ending: str) -> None:
    path = tmp_path / "schema.graphql"
    field = 'lookup(name: String = "#tag"): Thing!'
    prefix = f"type Query {{ items: [Thing # é ! ]{ending} ] # fake: String!{ending}  "
    data = (prefix + field + " }\ntype Thing { id: ID }").encode()
    path.write_bytes(data)
    graph = parse_file(str(path), strict=True)
    assert _dependencies(graph) == [
        ("schema:Query.items", "schema:Thing", EdgeConfidence.CERTAIN),
        ("schema:Query.lookup", "schema:Thing", EdgeConfidence.CERTAIN),
    ]
    assert "schema:Query.fake" not in graph.nodes
    assert graph.nodes["schema:Query.items"].return_type == TypeRef(
        "[Thing]", generic_args=(TypeRef("Thing"),)
    )
    owner = "schema:Query.lookup"
    loc = graph.nodes[owner].location
    assert source_slice(data, loc) == field
    (literal,) = reference_literals(str(path))
    assert source_slice(data, literal.location) == '"#tag"'
    query = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
    (origin,) = restored.error_trace(owner)["origins"]
    assert origin["expression"] == "Thing!"
    assert (origin["location"]["start_line"], origin["location"]["start_col"]) == (
        1 + prefix.count("\n"),
        len(prefix.rsplit("\n", 1)[-1].encode()),
    )


def test_error_after_graphql_comment_stays_visible(tmp_path: Path) -> None:
    path = tmp_path / "schema.graphql"
    path.write_bytes(b"# heading\rtype Query { missing: }")
    assert parse_file(str(path)).parse_diagnostics
