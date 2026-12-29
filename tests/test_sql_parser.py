"""Tests for PostgreSQL-oriented SQL graph extraction."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import detect_languages, parse_directory, parse_file, supported_languages
from trailmark.parsers.sql.parser import _tokens


@pytest.mark.mutation_fast
def test_nested_comment_scan_resumes_after_the_outer_close() -> None:
    # Bound the scanner itself so a backward step fails before the process timeout.
    comment = "/* outer /* inner */ still hidden */"
    tokens, _ = count_work(lambda: list(_tokens(comment + "SELECT")), max_work=1_000)
    assert tokens == [("SELECT", len(comment), len(comment) + 6)]


@pytest.mark.mutation_fast
def test_line_comment_scan_stops_at_eof_or_resumes_after_newline() -> None:
    # A missing newline must not restart the scan at offset zero.
    line = "SELECT -- hidden"
    tokens, _ = count_work(lambda: list(_tokens(line)), max_work=1_000)
    assert tokens == [("SELECT", 0, 6)]
    tokens, _ = count_work(lambda: list(_tokens(line + "\nFROM")), max_work=1_000)
    assert tokens == [("SELECT", 0, 6), ("FROM", len(line) + 1, len(line) + 5)]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("closed", [False, True])
def test_dollar_scan_cannot_revisit_the_opening_tag(closed: bool) -> None:
    literal = "$q$SELECT" + ("$q$" if closed else "")
    sql = "AS " + literal
    tokens, _ = count_work(lambda: list(_tokens(sql)), max_work=1_000)
    assert tokens == [("AS", 0, 2), (literal, 3, len(sql))]


@pytest.mark.mutation_fast
def test_sql_schema_routines_and_dependencies(tmp_path: Path) -> None:
    source = tmp_path / "schema.sql"
    source.write_text(
        "CREATE SCHEMA app;\n"
        "CREATE TABLE app.users (id bigint);\n"
        "CREATE VIEW app.active AS SELECT id FROM app.users;\n"
        "CREATE FUNCTION app.lookup(x int) RETURNS bigint LANGUAGE SQL "
        "AS $$ SELECT id FROM app.users $$;\n"
        "CREATE PROCEDURE app.refresh() LANGUAGE SQL AS $$ SELECT id FROM app.users $$;\n",
    )

    graph = parse_file(str(source), "sql")

    assert graph.nodes["schema:app"].kind == NodeKind.SCHEMA
    assert graph.nodes["schema:app.users"].kind == NodeKind.TABLE
    assert graph.nodes["schema:app.active"].kind == NodeKind.VIEW
    assert graph.nodes["schema:app.lookup"].kind == NodeKind.FUNCTION
    assert graph.nodes["schema:app.refresh"].kind == NodeKind.PROCEDURE
    assert graph.nodes["schema:app.lookup"].parameters[0].name == "x"
    dependencies = {
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CORRESPONDS_TO
    }
    assert ("schema:app.active", "schema:app.users") in dependencies
    assert ("schema:app.lookup", "schema:app.users") in dependencies
    assert ("schema:app.refresh", "schema:app.users") in dependencies


@pytest.mark.mutation_fast
@pytest.mark.parametrize("replace", [False, True])
def test_replacing_quoted_sql_body_keeps_unrelated_view_dependencies(
    tmp_path: Path, replace: bool
) -> None:
    source = tmp_path / "relations.sql"
    statements = (
        "CREATE TABLE current_items (id INT);\n"
        "CREATE TABLE retired_items (id INT);\n"
        "CREATE VIEW paired AS SELECT a.id FROM current_items a "
        "JOIN current_items b ON a.id = b.id;\n"
        "CREATE FUNCTION pick() RETURNS INT LANGUAGE SQL AS 'SELECT id FROM retired_items';\n"
    )
    if replace:
        statements += (
            "CREATE OR REPLACE FUNCTION pick() RETURNS INT LANGUAGE SQL AS "
            "'SELECT a.id FROM current_items a JOIN current_items b ON a.id = b.id';\n"
        )
    source.write_text(statements)
    graph = parse_file(str(source), "sql")
    assert not graph.parse_diagnostics
    assert graph.nodes["relations:pick"].location.start_line == (5 if replace else 4)
    assert sorted(
        edge.target_id
        for edge in graph.edges
        if edge.kind == EdgeKind.CONTAINS and edge.source_id == "relations"
    ) == [
        "relations:current_items",
        "relations:paired",
        "relations:pick",
        "relations:retired_items",
    ]
    assert sorted(
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CORRESPONDS_TO
    ) == [
        ("relations:paired", "relations:current_items"),
        ("relations:pick", "relations:current_items" if replace else "relations:retired_items"),
    ]


def test_sql_is_registered_and_auto_detected(tmp_path: Path) -> None:
    (tmp_path / "schema.sql").write_text("CREATE TABLE users (id bigint);")
    assert "sql" in supported_languages()
    assert "sql" in detect_languages(str(tmp_path))


def test_malformed_sql_returns_partial_graph(tmp_path: Path) -> None:
    source = tmp_path / "broken.sql"
    source.write_text("CREATE TABLE users (id bigint")
    graph = parse_file(str(source), "sql")
    assert graph.language == "sql"
    assert any(node.kind == NodeKind.MODULE for node in graph.nodes.values())


@pytest.mark.mutation_fast
def test_cross_file_dependency_keeps_real_table(tmp_path: Path) -> None:
    (tmp_path / "a_table.sql").write_text("CREATE TABLE app.users (id bigint);")
    (tmp_path / "z_view.sql").write_text("CREATE VIEW app.active AS SELECT id FROM app.users;")
    graph = parse_directory(str(tmp_path), "sql")
    assert graph.nodes["a_table:app.users"].kind == NodeKind.TABLE
    assert any(
        edge.source_id == "z_view:app.active"
        and edge.target_id == "a_table:app.users"
        and edge.kind == EdgeKind.CORRESPONDS_TO
        for edge in graph.edges
    )
    assert not any(
        node.kind == NodeKind.PROXY and node.name.endswith("app.users")
        for node in graph.nodes.values()
    )


@pytest.mark.mutation_fast
def test_single_file_unresolved_dependency_is_materialized(tmp_path: Path) -> None:
    source = tmp_path / "views.sql"
    source.write_text("CREATE VIEW app.active AS SELECT id FROM app.users;")
    graph = parse_file(str(source), "sql")

    edge = next(
        edge
        for edge in graph.edges
        if edge.source_id == "views:app.active"
        and edge.target_id == "views:app.users"
        and edge.kind == EdgeKind.CORRESPONDS_TO
    )
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_sql_function_invocation_is_not_relation_dependency(tmp_path: Path) -> None:
    source = tmp_path / "functions.sql"
    source.write_text(
        "CREATE TABLE app.events (id bigint);\n"
        "CREATE FUNCTION app.event_count() RETURNS bigint LANGUAGE SQL "
        "AS $$ SELECT count(*) FROM app.events $$;\n",
    )
    graph = parse_file(str(source), "sql")

    dependencies = {edge.target_id for edge in graph.edges if edge.kind == EdgeKind.CORRESPONDS_TO}
    assert "functions:app.events" in dependencies
    assert "functions:count" not in dependencies
    assert "functions:count" not in graph.nodes


@pytest.mark.mutation_fast
def test_parenthesized_view_joins_retain_all_relations_and_source_offsets(tmp_path: Path) -> None:
    source = tmp_path / "joined.sql"
    source.write_text(
        "CREATE TABLE customer (id int); CREATE TABLE address (id int);\n"
        "CREATE TABLE city (id int); CREATE TABLE country (id int);\n"
        "CREATE VIEW visible AS SELECT 'JOIN ignored' FROM (((customer c\n"
        "  JOIN address a ON ((c.id = a.id)))\n"
        "  /* é */ JOIN city ON ((a.id = city.id)))\n"
        "  JOIN country ON ((city.id = country.id)));\n"
        "CREATE VIEW separate AS SELECT * FROM customer;\n"
    )
    graph = parse_file(str(source))

    assert {
        (e.target_id, e.location.start_line, e.location.start_col)
        for e in graph.edges
        if e.source_id == "joined:visible" and e.kind == EdgeKind.CORRESPONDS_TO and e.location
    } == {
        ("joined:customer", 3, 53),
        ("joined:address", 4, 7),
        ("joined:city", 5, len("  /* é */ JOIN ".encode())),
        ("joined:country", 6, 7),
    }
    assert {e.target_id for e in graph.edges if e.source_id == "joined:separate"} == {
        "joined:customer"
    }
    assert not graph.call_sites


@pytest.mark.mutation_fast
@pytest.mark.parametrize("flow", ["", "  IF true THEN PERFORM 1; END IF;\n"])
def test_routine_variables_are_not_relation_dependencies(tmp_path: Path, flow: str) -> None:
    source = tmp_path / "report.sql"
    source.write_text(
        "CREATE FUNCTION refresh() RETURNS void LANGUAGE plpgsql AS $$\n"  # noqa: S608 -- test source
        "DECLARE result int; stamp date;\n"
        f"BEGIN\n{flow}"
        "  SELECT extract(year FROM stamp) INTO result FROM events;\n"
        "  INSERT INTO app.summary (total) VALUES (result);\n"
        "  DELETE FROM app.archive WHERE total = result;\n"
        "END $$;\n"
    )
    graph = parse_file(str(source))
    assert {
        e.target_id
        for e in graph.edges
        if e.source_id == "report:refresh" and e.kind == EdgeKind.CORRESPONDS_TO
    } == {"report:events", "report:app.summary", "report:app.archive"}


def test_commented_out_procedure_is_not_recovered(tmp_path: Path) -> None:
    source = tmp_path / "comments.sql"
    source.write_text("-- CREATE PROCEDURE app.disabled() LANGUAGE SQL AS $$ SELECT 1 $$;\n")
    graph = parse_file(str(source), "sql")

    assert "comments:app.disabled" not in graph.nodes


@pytest.mark.mutation_fast
def test_commented_out_relation_is_not_dependency(tmp_path: Path) -> None:
    source = tmp_path / "comments.sql"
    source.write_text(
        "CREATE TABLE app.events (id bigint);\n"
        "CREATE PROCEDURE app.refresh() LANGUAGE SQL\n"
        "-- FROM app.ignored\n"
        "AS $$ SELECT id FROM app.events $$;\n",
    )
    graph = parse_file(str(source), "sql")

    dependencies = {edge.target_id for edge in graph.edges if edge.kind == EdgeKind.CORRESPONDS_TO}
    assert "comments:app.events" in dependencies
    assert "comments:app.ignored" not in dependencies


@pytest.mark.mutation_fast
def test_dollar_quoted_body_dependency_is_extracted_despite_comment_markers(
    tmp_path: Path,
) -> None:
    source = tmp_path / "body.sql"
    source.write_text(
        "CREATE TABLE app.events (id bigint);\n"
        "CREATE PROCEDURE app.refresh() LANGUAGE SQL AS $$\n"
        "SELECT id FROM app.events; -- body comment marker remains inside body\n"
        "$$;\n",
    )
    graph = parse_file(str(source), "sql")

    assert any(
        edge.source_id == "body:app.refresh"
        and edge.target_id == "body:app.events"
        and edge.kind == EdgeKind.CORRESPONDS_TO
        for edge in graph.edges
    )


@pytest.mark.mutation_fast
def test_schema_and_unqualified_table_same_name_have_distinct_nodes(tmp_path: Path) -> None:
    source = tmp_path / "collision.sql"
    source.write_text(
        "CREATE SCHEMA foo;\n"
        "CREATE TABLE foo (id bigint);\n"
        "CREATE VIEW visible AS SELECT id FROM foo;\n",
    )
    graph = parse_file(str(source), "sql")

    assert graph.nodes["collision:foo"].kind == NodeKind.SCHEMA
    assert graph.nodes["collision:foo#table"].kind == NodeKind.TABLE
    assert any(
        edge.source_id == "collision:visible"
        and edge.target_id == "collision:foo#table"
        and edge.kind == EdgeKind.CORRESPONDS_TO
        for edge in graph.edges
    )
