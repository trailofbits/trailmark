"""PostgreSQL dependencies across comma-separated relation lists."""

from pathlib import Path

import pytest

from tests.parse_work import parse_work
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.parse import parse_directory, parse_file

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("quote", ["'", "$$"])
@pytest.mark.parametrize("shadow", [False, True])
def test_comma_read_uses_the_visible_binding(tmp_path: Path, quote: str, shadow: bool) -> None:
    (tmp_path / "tables.sql").write_text(
        "CREATE TABLE a(id INT); CREATE TABLE b(id INT); CREATE TABLE aux(id INT);"
    )
    cte = "WITH b AS (SELECT id FROM aux) " if shadow else ""
    definition = (
        f"CREATE FUNCTION pick() RETURNS INT LANGUAGE SQL AS {quote} "  # noqa: S608 -- test source
        f"{cte}SELECT a.id FROM a, /* é */ b WHERE a.id=b.id; {quote};"
    )
    (tmp_path / "read.sql").write_text(definition)
    graph = parse_directory(str(tmp_path), "sql", strict=True)
    assert not graph.parse_diagnostics
    edges = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert sorted((e.source_id, e.target_id) for e in edges) == [
        ("read:pick", "tables:a"),
        ("read:pick", "tables:aux" if shadow else "tables:b"),
    ]
    for edge in edges:
        if quote == "'":
            assert edge.confidence == EdgeConfidence.INFERRED
        else:
            assert edge.confidence == EdgeConfidence.CERTAIN
            assert edge.location is not None
            name = graph.nodes[edge.target_id].name
            operand = {"a": b"a,", "b": b"b WHERE", "aux": b"aux)"}[name]
            assert edge.location.start_col == definition.encode().index(operand)


@pytest.mark.parametrize("quote", ["'", "$$"])
@pytest.mark.parametrize(
    ("body", "names"),
    [
        ("SELECT * FROM a, b JOIN c USING(id), d", ["a", "b", "c", "d"]),
        ("SELECT * FROM a,(b JOIN c ON b.id=c.id),d", ["a", "b", "c", "d"]),
        ("SELECT a.id FROM a JOIN b conflict ON conflict.id=a.id, c", ["a", "b", "c"]),
        (
            "SELECT * FROM ROWS FROM (generate_series(1,3), generate_series(4,5)) f,b",
            ["b"],
        ),
        ("SELECT id AS from,score FROM a", ["a"]),
        ("SELECT a.id FROM a, loop, b", ["a", "b", "loop"]),
        (
            "SELECT row_number() OVER w FROM a WINDOW w AS (ORDER BY id),v AS (ORDER BY score)",
            ["a"],
        ),
        ("SELECT * FROM a JOIN b ON ARRAY[a.id,b.id]=ARRAY[17,17], c", ["a", "b", "c"]),
        (
            "SELECT * FROM a, LATERAL (SELECT b.id, c.id FROM b,c WHERE b.id=a.id) q,d",
            ["a", "b", "c", "d"],
        ),
        (
            "SELECT * FROM a, LATERAL generate_series(1,a.id) g, generate_series(2,3) h, c",
            ["a", "c"],
        ),
        (
            "WITH b AS (SELECT id FROM c) SELECT * FROM a, (SELECT b.id FROM d,b) q",
            ["a", "c", "d"],
        ),
        (
            "SELECT * FROM (WITH b AS (SELECT 1) SELECT * FROM a,b) q, b",
            ["a", "b"],
        ),
        ("WITH b AS (SELECT b.id FROM a,b) SELECT * FROM a,b", ["a", "b"]),
        ("WITH b AS (SELECT id FROM a) SELECT * FROM a,b; SELECT * FROM a,b", ["a", "b"]),
        ('SELECT * FROM a, ONLY (app.b), app."C"', ["a", 'app."C"', "app.b"]),
        (
            "UPDATE a SET id=17, score=21 FROM b,c WHERE a.id=b.id AND c.id=b.id "
            "RETURNING a.id,a.score",
            ["a", "b", "c"],
        ),
        (
            "DELETE FROM a USING b,c WHERE b.id=c.id AND b.id=a.id RETURNING a.id,a.score",
            ["a", "b", "c"],
        ),
        (
            "WITH c AS (SELECT id FROM aux) DELETE FROM a USING b,c WHERE b.id=c.id",
            ["a", "aux", "b"],
        ),
        (
            "INSERT INTO a(id,score) SELECT b.id,c.id FROM b,c "
            "ON CONFLICT (id) DO UPDATE SET id=17,score=21",
            ["a", "b", "c"],
        ),
        (
            "MERGE INTO a USING b ON a.id=b.id WHEN MATCHED THEN UPDATE SET id=17,score=21",
            ["a", "b"],
        ),
        ("SELECT id,score FROM a GROUP BY id,score ORDER BY id,score", ["a"]),
        ("SELECT * FROM a t,b s FOR UPDATE OF t,s", ["a", "b"]),
        ("SELECT score,id FROM a UNION ALL SELECT score,id FROM a", ["a"]),
        ("SELECT * FROM a x(id,score), b AS t(id)", ["a", "b"]),
        ("SELECT a.id IS DISTINCT FROM b.id, b.id FROM a,b", ["a", "b"]),
    ],
)
def test_routine_source_lists_end_at_their_own_depth(
    tmp_path: Path, quote: str, body: str, names: list[str]
) -> None:
    source = tmp_path / "lists.sql"
    source.write_text(
        "CREATE TABLE a(id INT PRIMARY KEY, score INT);\n"
        "CREATE TABLE b(id INT); CREATE TABLE c(id INT); CREATE TABLE d(id INT);\n"
        'CREATE TABLE aux(id INT); CREATE TABLE app.b(id INT); CREATE TABLE app."C"(id INT);\n'
        "CREATE TABLE loop(id INT);\n"
        f"CREATE PROCEDURE run() LANGUAGE SQL AS {quote} {body}; {quote};"
    )
    graph = parse_file(str(source), "sql")
    assert sorted(
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    ) == [("lists:run", f"lists:{name}") for name in names]
    assert not any(edge.kind == EdgeKind.CALLS for edge in graph.edges)


@pytest.mark.parametrize("kind", ["VIEW", "MATERIALIZED VIEW"])
@pytest.mark.parametrize("shadow", [False, True])
def test_view_source_list_keeps_only_visible_tables(
    tmp_path: Path, kind: str, shadow: bool
) -> None:
    source = tmp_path / "views.sql"
    binding = "WITH b AS (SELECT id FROM c) " if shadow else ""
    statement = (
        f"CREATE {kind} read_ids AS {binding}"  # noqa: S608 -- test source
        "SELECT a.id FROM a, /* é */ b WHERE a.id=b.id;"
    )
    source.write_text(
        "CREATE TABLE a(id INT); CREATE TABLE b(id INT); CREATE TABLE c(id INT);\n" + statement
    )
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    edges = [edge for edge in graph.edges if edge.kind == EdgeKind.CORRESPONDS_TO]
    expected = ["views:a", "views:c" if shadow else "views:b"]
    assert sorted(edge.target_id for edge in edges) == expected
    for edge in edges:
        assert edge.source_id == "views:read_ids"
        assert edge.confidence == EdgeConfidence.CERTAIN
        assert edge.location is not None
        operand = {"views:a": b"a,", "views:b": b"b WHERE", "views:c": b"c)"}[edge.target_id]
        assert edge.location.start_col == statement.encode().index(operand)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT a.id,b.id FROM a,b INTO x,y;",
        "FOR x IN SELECT a.id FROM a,b LOOP RAISE NOTICE ''result %'', x; END LOOP;",
    ],
)
def test_plpgsql_source_lists_end_before_output_variables(tmp_path: Path, statement: str) -> None:
    source = tmp_path / "commands.sql"
    source.write_text(
        "CREATE TABLE a(id INT); CREATE TABLE b(id INT);\n"
        "CREATE FUNCTION pick() RETURNS INT LANGUAGE plpgsql AS 'DECLARE x INT; y INT; BEGIN "
        f"{statement} RETURN x; END;';"
    )
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    assert sorted(
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    ) == [("commands:pick", "commands:a"), ("commands:pick", "commands:b")]


def test_expression_lists_do_not_multiply_relation_scan_work(tmp_path: Path) -> None:
    source = tmp_path / "wide.sql"

    def scan(size: int) -> int:
        fields = ", ".join(f"a.id AS field{i}" for i in range(size))
        keys = ", ".join(f"field{i}" for i in range(size))
        source.write_text(
            "CREATE TABLE a(id INT); CREATE TABLE c(id INT);\n"  # noqa: S608 -- test source
            "CREATE PROCEDURE p() LANGUAGE SQL AS 'WITH b AS (SELECT 1) "
            f"SELECT {fields} FROM a,b,c ORDER BY {keys};';"
        )
        graph, work = parse_work(source, language="sql", max_work=800_000)
        assert [
            (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
        ] == [("wide:p", "wide:a"), ("wide:p", "wide:c")]
        return work

    small = scan(64)
    assert scan(256) < 6 * small
