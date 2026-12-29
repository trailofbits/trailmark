"""Checks for CTE shadowing in lexical and native SQL routine bodies."""

from pathlib import Path

import pytest

from tests.parse_work import parse_work
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.parse import parse_file

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("quote", ["'", "$$"])
@pytest.mark.parametrize(
    ("body", "wanted"),
    [
        ("WITH items AS (VALUES (99)) SELECT * FROM items", []),
        ("WITH items AS (SELECT id FROM aux) SELECT id FROM items", ["aux"]),
        ("WITH items AS (SELECT id FROM items) SELECT id FROM items", ["items"]),
        ("WITH items AS (VALUES (1)) SELECT id FROM app.items", ["app.items"]),
        ("WITH items AS (VALUES (1)) SELECT * FROM ONLY items", []),
        ("WITH items AS (VALUES (1)) SELECT * FROM ONLY (items)", []),
        ("WITH items AS (VALUES (1)) SELECT 1 FROM aux JOIN items ON true", ["aux"]),
        ("WITH items AS (VALUES (1)) INSERT INTO items SELECT * FROM items", ["items"]),
        ("WITH items AS (VALUES (1)) DELETE FROM items", ["items"]),
        (
            "WITH items(id) AS (VALUES (58)) DELETE FROM aux USING items WHERE aux.id=items.id",
            ["aux"],
        ),
        (
            "WITH items(id) AS (VALUES (58)) MERGE INTO aux USING items ON aux.id=items.id "
            "WHEN MATCHED THEN DO NOTHING",
            ["aux"],
        ),
        ("WITH items AS (VALUES (1)) UPDATE items SET id=99", ["items"]),
        ("WITH items AS (VALUES (1)) SELECT * FROM items; SELECT id FROM items", ["items"]),
        ("SELECT id FROM items; WITH items AS (VALUES (1)) SELECT * FROM items", ["items"]),
        ('WITH "ITEMS" AS (VALUES (1)) SELECT * FROM items', ["items"]),
        ('WITH "items" AS (VALUES (1)) SELECT * FROM ITEMS', []),
        (
            "WITH items(id) AS NOT MATERIALIZED (SELECT id FROM aux), "
            "q AS MATERIALIZED (SELECT id FROM items) SELECT id FROM q",
            ["aux"],
        ),
        (
            "WITH RECURSIVE items(n) AS (VALUES (1) UNION ALL "
            "SELECT n+1 FROM items WHERE n<3) SELECT n FROM items",
            [],
        ),
        (
            "WITH RECURSIVE q AS (SELECT * FROM items), items AS (VALUES (1)) SELECT * FROM q",
            [],
        ),
        (
            "WITH items AS (SELECT id FROM aux) SELECT * FROM "
            "(WITH items AS (SELECT * FROM items) SELECT * FROM items) inner_q "
            "JOIN items outer_q ON true",
            ["aux"],
        ),
        (
            "SELECT * FROM (WITH items AS (SELECT id FROM aux) SELECT * FROM items) q "
            "JOIN items ON true",
            ["aux", "items"],
        ),
    ],
)
def test_cte_visibility_in_quoted_routines(
    tmp_path: Path, body: str, wanted: list[str], quote: str
) -> None:
    source = tmp_path / "cte.sql"
    source.write_text(
        "CREATE TABLE items(id INT);\n"
        "CREATE TABLE aux(id INT);\n"
        "CREATE TABLE app.items(id INT);\n"
        f"CREATE PROCEDURE run() LANGUAGE SQL AS {quote} {body}; {quote};\n"
    )
    # A closing dollar delimiter must not restart the token scan.
    graph, _ = parse_work(source, language="sql", max_work=50_000)
    assert "cte:run" in graph.nodes
    assert [
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    ] == [("cte:run", f"cte:{name}") for name in wanted]


@pytest.mark.parametrize("quote", ["'", "$$"])
def test_cte_target_scope_preserves_real_native_site(tmp_path: Path, quote: str) -> None:
    source = tmp_path / "cte.sql"
    definition = (
        f"CREATE FUNCTION pick() RETURNS INT LANGUAGE SQL AS {quote} "  # noqa: S608 -- test source
        "WITH items AS (SELECT /* é */ id FROM aux) SELECT id FROM items; "
        f"{quote};"
    )
    source.write_text("CREATE TABLE items(id INT);\nCREATE TABLE aux(id INT);\n" + definition)
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert (edge.source_id, edge.target_id) == ("cte:pick", "cte:aux")
    if quote == "$$":
        assert edge.confidence == EdgeConfidence.CERTAIN
        assert edge.location is not None
        assert edge.location.start_line == 3
        assert edge.location.start_col == definition.encode().index(b"aux")
    else:
        assert edge.confidence == EdgeConfidence.INFERRED


def test_native_cte_read_cannot_claim_a_later_real_table_site(tmp_path: Path) -> None:
    source = tmp_path / "cte.sql"
    definition = (
        "CREATE PROCEDURE run() LANGUAGE SQL AS $$ SELECT * FROM "
        "(WITH items AS (SELECT id FROM aux) SELECT * FROM items) q "
        "JOIN items ON true; $$;"
    )
    source.write_text("CREATE TABLE items(id INT);\nCREATE TABLE aux(id INT);\n" + definition)
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    (edge,) = [
        e for e in graph.edges if e.target_id == "cte:items" and e.kind == EdgeKind.CORRESPONDS_TO
    ]
    assert edge.source_id == "cte:run"
    assert edge.confidence == EdgeConfidence.CERTAIN
    assert edge.location is not None
    assert edge.location.start_col == definition.rindex("items")


def test_cte_name_cannot_shadow_a_schema(tmp_path: Path) -> None:
    source = tmp_path / "cte.sql"
    source.write_text(
        "CREATE TABLE app.items(id INT);\n"
        "CREATE FUNCTION pick() RETURNS INT LANGUAGE SQL AS "
        "'WITH app AS (SELECT 1) SELECT id FROM app.items';"
    )
    graph = parse_file(str(source), "sql")
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert (edge.source_id, edge.target_id) == ("cte:pick", "cte:app.items")


def test_update_target_keeps_its_location_with_a_local_source(tmp_path: Path) -> None:
    source = tmp_path / "changes.sql"
    definition = (
        "CREATE PROCEDURE run() LANGUAGE SQL AS $$ "
        "WITH q AS (SELECT * FROM aux) UPDATE items SET id=q.id FROM q; $$;"
    )
    source.write_text("CREATE TABLE items(id INT);\nCREATE TABLE aux(id INT);\n" + definition)
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    edges = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert sorted(e.target_id for e in edges) == ["changes:aux", "changes:items"]
    for edge in edges:
        assert edge.source_id == "changes:run"
        assert edge.confidence == EdgeConfidence.CERTAIN
        assert edge.location is not None
        assert edge.location.start_col == definition.index(graph.nodes[edge.target_id].name)


@pytest.mark.parametrize(
    "tail", ["WITH", "WITH broken AS (SELECT 1", "WITH local AS (SELECT 1) SELECT * FROM ONLY"]
)
def test_incomplete_cte_keeps_the_declaration(tmp_path: Path, tail: str) -> None:
    source = tmp_path / "cte.sql"
    source.write_text(f"CREATE PROCEDURE run() LANGUAGE SQL AS '{tail}';")
    graph = parse_file(str(source), "sql")
    assert "cte:run" in graph.nodes
    assert not any(e.kind == EdgeKind.CORRESPONDS_TO for e in graph.edges)
