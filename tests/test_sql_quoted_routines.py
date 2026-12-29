"""Source ownership and relation evidence for PostgreSQL LANGUAGE SQL literals."""

from pathlib import Path

import pytest

from tests.parse_work import parse_work
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind, Parameter, TypeRef
from trailmark.parse import parse_directory, parse_file

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(
    ("body", "recovered", "confidence"),
    [
        ("'SELECT id FROM items WHERE id = x'", False, EdgeConfidence.INFERRED),
        ("$$SELECT id FROM items WHERE id = x$$", True, EdgeConfidence.INFERRED),
        ("$$ SELECT id FROM items WHERE id = x; $$", False, EdgeConfidence.CERTAIN),
    ],
)
def test_sql_body_quoting_keeps_dependency_and_default(
    tmp_path: Path, body: str, recovered: bool, confidence: EdgeConfidence
) -> None:
    source = tmp_path / "schema.sql"
    definition = f"CREATE FUNCTION one(x INT DEFAULT 17) RETURNS integer LANGUAGE SQL AS {body}"
    source.write_text(f"CREATE TABLE items(id INT);\n{definition};\n")
    graph = parse_file(str(source), "sql")

    routine = graph.nodes["schema:one"]
    assert routine.kind == NodeKind.FUNCTION
    assert routine.parameters == (Parameter("x", TypeRef("INT"), default="17"),)
    assert routine.location.start_line == routine.location.end_line == 2
    # The native declaration excludes the terminator. Recovery spans the statement.
    assert routine.location.end_col == len(definition) + int(recovered)
    assert bool(graph.parse_diagnostics) == recovered
    assert not any(edge.kind == EdgeKind.CALLS for edge in graph.edges)
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert (edge.source_id, edge.target_id) == ("schema:one", "schema:items")
    assert edge.confidence == confidence
    assert dict(edge.attributes) == {"relationship": "sql_dependency", "sql_reference": "items"}
    if confidence == EdgeConfidence.CERTAIN:
        assert edge.location is not None
        assert edge.location.start_col == definition.index("items")


def test_quoted_procedure_body_belongs_to_its_overload(tmp_path: Path) -> None:
    (tmp_path / "tables.sql").write_text('CREATE TABLE app."Items" (id INT);\n')
    (tmp_path / "write.sql").write_text(
        "CREATE PROCEDURE app.save(x INT) AS /* body */ '\n"
        "  -- FROM line_comment\n"
        '  UPDATE app."Items" SET id = x /* JOIN outer /* FROM nested */ */\n'
        "  WHERE ''FROM decoy; JOIN another'' <> '''';\n"
        "' LANGUAGE /* choice */ sQl;\n"
        "CREATE PROCEDURE app.save(x TEXT) LANGUAGE SQL AS 'SELECT 1';\n"
        "SELECT * FROM adjacent;\n"
    )
    graph = parse_directory(str(tmp_path), "sql")
    assert not graph.parse_diagnostics
    procedures = {
        unit.parameters[0].type_ref.name: unit
        for unit in graph.nodes.values()
        if unit.kind == NodeKind.PROCEDURE and unit.parameters[0].type_ref is not None
    }
    assert set(procedures) == {"INT", "TEXT"}
    assert (procedures["INT"].location.start_line, procedures["INT"].location.end_line) == (1, 5)
    assert procedures["TEXT"].location.start_line == 6
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert edge.source_id == procedures["INT"].id
    assert edge.target_id == 'tables:app."Items"'
    assert graph.nodes[edge.target_id].kind == NodeKind.TABLE
    assert edge.confidence == EdgeConfidence.INFERRED


def test_only_sql_definition_strings_can_name_relations(tmp_path: Path) -> None:
    source = tmp_path / "constants.sql"
    source.write_text(
        "CREATE VIEW saved AS SELECT 'FROM literal' AS value;\n"
        "CREATE FUNCTION label(x TEXT DEFAULT 'FROM param') RETURNS text LANGUAGE SQL "
        "SET search_path TO 'FROM config' AS 'SELECT ''FROM constant''';\n"
        "CREATE FUNCTION direct() RETURNS text LANGUAGE SQL RETURN 'FROM value';\n"
        "CREATE FUNCTION other() RETURNS integer AS 'from foreign_module import f' "
        "LANGUAGE plpython3u SET app.mode TO 'sql';\n"
        "CREATE FUNCTION external_code() RETURNS integer LANGUAGE C AS 'FROM library', 'sym';\n"
    )
    graph = parse_file(str(source), "sql")
    assert {u.name for u in graph.nodes.values() if u.kind == NodeKind.FUNCTION} == {
        "label",
        "direct",
        "other",
        "external_code",
    }
    assert graph.nodes["constants:label"].parameters[0].default == "'FROM param'"
    assert graph.nodes["constants:saved"].kind == NodeKind.VIEW
    assert not any(edge.kind == EdgeKind.CORRESPONDS_TO for edge in graph.edges)


@pytest.mark.parametrize(
    "options",
    [
        "LANGUAGE SQL SET app.language TO 'FROM config' AS 'SELECT id FROM items'",
        "AS 'SELECT id FROM items' LANGUAGE 'sql'",
    ],
)
def test_language_option_is_independent_of_configuration(tmp_path: Path, options: str) -> None:
    source = tmp_path / "config.sql"
    source.write_text(
        f"CREATE TABLE items(id INT);\nCREATE FUNCTION get_id() RETURNS INT {options}"
    )
    graph = parse_file(str(source), "sql")
    assert [
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CORRESPONDS_TO
    ] == [("config:get_id", "config:items")]


@pytest.mark.parametrize(
    "tail",
    [
        "'SELECT id FROM it",
        "'SELECT id FROM it''",
        "'SELECT id FROM it'\n'ems';",
        "E'SELECT id FROM it';",
        "$body$SELECT id FROM it",
    ],
)
def test_unsupported_or_incomplete_literals_do_not_name_a_relation(
    tmp_path: Path, tail: str
) -> None:
    source = tmp_path / "partial.sql"
    source.write_text(f"CREATE FUNCTION get_id() RETURNS INT LANGUAGE SQL AS {tail}")
    graph, _ = parse_work(source, language="sql", max_work=20_000)
    assert "partial:get_id" in graph.nodes
    assert not any(edge.kind == EdgeKind.CORRESPONDS_TO for edge in graph.edges)


@pytest.mark.parametrize("terminator", ["", ";"])
def test_dollar_delimiter_cannot_extend_a_table_name(tmp_path: Path, terminator: str) -> None:
    source = tmp_path / "end.sql"
    definition = (
        "CREATE TABLE items(id INT);\n"
        "CREATE FUNCTION pick() RETURNS INT LANGUAGE SQL AS $$SELECT id FROM items$$"
    )
    source.write_text(definition + terminator)
    graph = parse_file(str(source), "sql")
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert (edge.source_id, edge.target_id) == ("end:pick", "end:items")
    assert "end:items$$" not in graph.nodes


@pytest.mark.parametrize("quote", ["'", "$$"])
@pytest.mark.parametrize(
    "body",
    [
        "SELECT id FROM items FOR UPDATE SKIP LOCKED",
        "SELECT id FROM items FOR NO KEY UPDATE NOWAIT",
        "SELECT id FROM items WHERE id IS NOT DISTINCT FROM x",
        "SELECT id AS distinct FROM items WHERE id IS DISTINCT FROM x",
        "SELECT id FROM ONLY items",
        "SELECT id FROM ONLY (items)",
        "UPDATE ONLY items SET id = x RETURNING id",
        "SELECT id FROM items CROSS JOIN LATERAL generate_series(1, 1)",
        "INSERT INTO items(id) VALUES(x) ON CONFLICT(id) DO UPDATE SET id=x RETURNING id",
    ],
)
def test_relation_modifiers_and_operands_do_not_name_tables(
    tmp_path: Path, body: str, quote: str
) -> None:
    source = tmp_path / "modifiers.sql"
    source.write_text(
        "CREATE TABLE items (id INT PRIMARY KEY);\n"
        f"CREATE FUNCTION pick(x INT) RETURNS INT LANGUAGE SQL AS {quote}{body}{quote};"
    )
    graph = parse_file(str(source), "sql")
    assert [
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CORRESPONDS_TO
    ] == [("modifiers:pick", "modifiers:items")]


def test_single_quoted_plpgsql_uses_static_sql_only(tmp_path: Path) -> None:
    source = tmp_path / "routine.sql"
    source.write_text(
        "CREATE TABLE items (id INT);\n"
        "CREATE FUNCTION pick() RETURNS INT AS 'DECLARE result INT; BEGIN "
        "IF true THEN UPDATE items SET id = id + 1 RETURNING id INTO result; END IF; "
        "EXECUTE ''SELECT id FROM dynamic WHERE id=$1'' USING result; "
        "RETURN result; END;' LANGUAGE plpgsql;"
    )
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO]
    assert (edge.source_id, edge.target_id) == ("routine:pick", "routine:items")
    assert edge.confidence == EdgeConfidence.INFERRED


@pytest.mark.parametrize(
    "body",
    [
        "RETURN (SELECT id FROM items)",
        "BEGIN ATOMIC SELECT id FROM items; END",
        "BEGIN ATOMIC SELECT id FROM ONLY (items); END",
        "BEGIN ATOMIC SELECT id FROM items FOR UPDATE SKIP LOCKED; END",
        "AS 'SELECT id FROM items'",
    ],
)
def test_configuration_from_current_is_outside_the_routine_body(tmp_path: Path, body: str) -> None:
    source = tmp_path / "settings.sql"
    source.write_text(
        "CREATE TABLE items (id INT);\n"
        f"CREATE FUNCTION pick() RETURNS INT SET work_mem FROM CURRENT LANGUAGE SQL {body};"
    )
    graph = parse_file(str(source), "sql")
    assert [
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CORRESPONDS_TO
    ] == [("settings:pick", "settings:items")]


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1 FROM ONLY",
        "SELECT 1 FROM app.",
        "SELECT 1 FROM app.123",
        "SELECT 1 FROM (SELECT 1) AS nested",
        "SELECT 1 FROM app.rows(1)",
        "SELECT 1 FROM generate_series(1, 2)",
    ],
)
def test_incomplete_and_non_table_operands_do_not_create_proxies(
    tmp_path: Path, query: str
) -> None:
    source = tmp_path / "operands.sql"
    source.write_text(f"CREATE FUNCTION pick() RETURNS INT LANGUAGE SQL AS '{query}';")
    graph = parse_file(str(source), "sql")
    assert "operands:pick" in graph.nodes
    assert not any(e.kind == EdgeKind.CORRESPONDS_TO for e in graph.edges)


@pytest.mark.parametrize("quote", ["'", "$$", "$body$"])
@pytest.mark.parametrize(
    "action",
    [
        "MERGE INTO items t USING aux s ON t.id < s.id WHEN MATCHED THEN UPDATE SET id=s.id",
        "MERGE INTO items t USING (SELECT id FROM aux) s ON t.id < s.id "
        "WHEN MATCHED THEN UPDATE SET id=s.id",
        "DELETE FROM items t USING aux s WHERE t.id=s.id",
    ],
)
def test_dml_has_source_and_destination_but_no_action_table(
    tmp_path: Path, quote: str, action: str
) -> None:
    source = tmp_path / "changes.sql"
    body = f"{quote} {action}; {quote}" if quote == "$body$" else f"{quote}{action}{quote}"
    source.write_text(
        "CREATE TABLE items(id INT);\n"
        "CREATE TABLE aux(id INT);\n"
        f"CREATE PROCEDURE apply_change() LANGUAGE SQL AS {body};"
    )
    graph = parse_file(str(source), "sql")
    assert sorted(
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    ) == [("changes:apply_change", "changes:aux"), ("changes:apply_change", "changes:items")]
    if quote == "$body$":
        (target,) = (
            e
            for e in graph.edges
            if e.target_id == "changes:items" and e.kind == EdgeKind.CORRESPONDS_TO
        )
        assert target.confidence == EdgeConfidence.CERTAIN
        assert target.location is not None
        assert target.location.start_col == source.read_text().splitlines()[2].index("items")


@pytest.mark.parametrize("quote", ["'", "$$"])
def test_cursor_positions_do_not_reference_a_namesake_table(tmp_path: Path, quote: str) -> None:
    source = tmp_path / "cursors.sql"
    source.write_text(
        "CREATE TABLE items(id INT);\n"  # noqa: S608 -- test source
        "CREATE TABLE aux(id INT);\n"
        f"CREATE FUNCTION pick() RETURNS INT LANGUAGE plpgsql AS {quote}"
        "DECLARE aux SCROLL CURSOR FOR SELECT id FROM items; result INT; BEGIN "
        "OPEN aux; MOVE FIRST FROM aux; FETCH RELATIVE 0 FROM aux INTO result; "
        f"CLOSE aux; RETURN result; END;{quote};"
    )
    graph = parse_file(str(source), "sql")
    assert [
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    ] == [("cursors:pick", "cursors:items")]
