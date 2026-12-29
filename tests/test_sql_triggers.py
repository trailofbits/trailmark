"""A PostgreSQL trigger registers a zero-argument function at one DDL site."""

from pathlib import Path
from typing import Any

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_directory, parse_roots
from trailmark.query import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def _function(name: str, result: str = "trigger") -> str:
    return (
        f"CREATE FUNCTION {name}() RETURNS {result} LANGUAGE plpgsql "
        "AS $$ BEGIN RETURN NEW; END; $$;\n"
    )


def _trigger(name: str, *, role: str = "FUNCTION", arguments: str = "") -> str:
    return (
        'CREATE TRIGGER save BEFORE INSERT ON app."Events" FOR EACH ROW '
        f"EXECUTE {role} {name}({arguments});\n"
    )


def _inspect(root: Path, **files: str) -> QueryEngine:
    for name, source in files.items():
        (root / f"{name}.sql").write_text(source)
    return QueryEngine.from_directory(str(root), language="auto")


def _sites(engine: QueryEngine) -> list[dict[str, Any]]:
    return [e for e in engine.entrypoint_evidence() if e["rule"] == "postgresql.trigger"]


@pytest.mark.parametrize("role", ["FUNCTION", "PROCEDURE"])
@pytest.mark.parametrize("quote", ["'", "$$"])
def test_trigger_after_quoted_overloads_keeps_the_site_and_both_owners(
    tmp_path: Path, role: str, quote: str
) -> None:
    prefix = "/* café */ "
    site = _trigger("app.changed", role=role, arguments="'3'")
    path = tmp_path / "setup.sql"
    path.write_text(
        "CREATE SCHEMA app;\n"  # noqa: S608 -- test source
        "CREATE TABLE app.items (id INT);\n"
        "CREATE TABLE app.other_items (id INT);\n"
        'CREATE TABLE app."Events"(id INT);\n'
        "CREATE FUNCTION app.changed() RETURNS trigger LANGUAGE plpgsql AS "
        f"{quote}BEGIN NEW.id := (SELECT id FROM app.items); RETURN NEW; END;{quote};\n"
        "CREATE FUNCTION app.changed(x INT) RETURNS INT LANGUAGE SQL AS "
        f"{quote}SELECT id+x FROM app.other_items{quote};\n" + prefix + site
    )
    graph = parse_directory(str(tmp_path), "sql")
    graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
    assert sorted(
        (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CORRESPONDS_TO
    ) == [
        ("setup:app.changed@5_0", "setup:app.items"),
        ("setup:app.changed@6_0", "setup:app.other_items"),
    ]
    engine = QueryEngine.from_graph(graph)
    assert len(facts := _sites(engine)) == 1
    [fact] = facts
    assert (fact["node_id"], fact["binding"]) == ("setup:app.changed@5_0", "resolved")
    assert fact["details"]["argument_count"] == 1
    assert fact["location"] == {
        "file_path": str(path),
        "start_line": 7,
        "end_line": 7,
        "start_col": len(prefix.encode()),
        "end_col": len((prefix + site.rstrip(";\n")).encode()),
    }
    assert engine.callers_of(fact["node_id"]) == []
    assert _sites(QueryEngine.from_snapshot(engine.to_snapshot())) == [fact]
    assert bool(engine.parse_diagnostics()) == (quote == "$$")


@pytest.mark.parametrize("role", ["FUNCTION", "/* earlier syntax */ PROCEDURE"])
@pytest.mark.parametrize("reverse", [False, True])
def test_trigger_arguments_do_not_select_an_overload(
    tmp_path: Path, role: str, reverse: bool
) -> None:
    eligible = _function("app.changed", "pg_catalog.trigger")
    decoy = "CREATE FUNCTION app.changed(x int) RETURNS int LANGUAGE SQL AS $$ SELECT x; $$;\n"
    declarations = decoy + eligible if reverse else eligible + decoy
    site = _trigger("APP.Changed", role=role, arguments="17")
    engine = _inspect(tmp_path, api=declarations, install="-- café\nBEGIN;\n" + site + "COMMIT;")
    [fact] = _sites(engine)
    target = "api:app.changed@2_0" if reverse else "api:app.changed@1_0"
    assert (fact["node_id"], fact["source_id"], fact["symbol"]) == (
        target,
        "install",
        "APP.Changed",
    )
    assert fact["binding"] == "resolved"
    assert fact["basis"] == "language"
    assert fact["unresolved"] == ["runtime_activation", "migration_order"]
    assert fact["location"] == {
        "file_path": str(tmp_path / "install.sql"),
        "start_line": 3,
        "start_col": 0,
        "end_line": 3,
        "end_col": len(site.rstrip(";\n")),
    }
    assert fact["details"] == {"trigger": "save", "relation": 'app."Events"', "argument_count": 1}
    assert fact["arguments"] == []
    assert engine.callers_of(target) == []
    assert _sites(QueryEngine.from_snapshot(engine.to_snapshot())) == [fact]
    assert [t["node_id"] for t in engine.attack_surface() if t["kind"] == "database"] == [
        "api:app.changed@1_0",
        "api:app.changed@2_0",
    ]


def test_retarget_changes_one_registration_without_reclassifying_a_routine(tmp_path: Path) -> None:
    source = _function("app.changed") + _function('app."Changed"', '"trigger"')
    stable = _trigger("app.changed").replace("save", "steady")
    engines = []
    for handler in ("app.changed", 'app."Changed"'):
        engine = _inspect(tmp_path, declarations=source, install=_trigger(handler) + stable)
        assert sorted((f["location"]["start_line"], f["node_id"]) for f in _sites(engine)) == [
            (1, f"declarations:{handler}"),
            (2, "declarations:app.changed"),
        ]
        engines.append(engine)
    diff = engines[1].diff_against(engines[0])
    [added] = diff["entrypoint_evidence"]["added"]
    [removed] = diff["entrypoint_evidence"]["removed"]
    assert added["node"]["name"] == 'app."Changed"'
    assert removed["node"]["name"] == "app.changed"
    assert (
        dict(added["details"])
        == dict(removed["details"])
        == {
            "trigger": "save",
            "relation": 'app."Events"',
            "argument_count": 0,
        }
    )
    assert engines[0].attack_surface() == engines[1].attack_surface()
    assert not any(diff["edges"].values())


def test_constraint_trigger_uses_on_relation_and_execute_target(tmp_path: Path) -> None:
    engine = _inspect(
        tmp_path,
        install=(
            'CREATE CONSTRAINT TRIGGER "Enforce" AFTER INSERT ON app.orders FROM app.customers\n'
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.id > 1)\n"
            "EXECUTE FUNCTION app.verify('id', 'name');"
        ),
        api=_function("app.verify") + _function("app.customers"),
    )
    [fact] = _sites(engine)
    assert fact["details"] == {
        "trigger": '"Enforce"',
        "relation": "app.orders",
        "argument_count": 2,
    }
    assert fact["node_id"] == "api:app.verify"
    assert fact["location"]["end_line"] == 3


def test_quoted_dots_and_a_later_declaration_preserve_ownership(tmp_path: Path) -> None:
    selected = '"App"."change.now"'
    engine = _inspect(
        tmp_path,
        api=(
            "-- λ\n"
            + _trigger(selected, arguments="'x,y', 'z'")
            + _function('"App.change.now"')
            + _function(selected)
        ),
    )
    assert engine.parse_diagnostics() == []
    [site] = _sites(engine)
    assert (site["node_id"], site["symbol"]) == (f"api:{selected}", selected)
    assert site["details"]["argument_count"] == 2
    assert site["location"]["start_line"] == 2


def test_unrelated_recovery_does_not_hide_or_extend_a_registration(tmp_path: Path) -> None:
    transaction = (
        "BEGIN;\n"
        "CREATE PROCEDURE app.act() LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;\n"
        "SAVEPOINT attempt;\n"
        + _trigger("app.changed")
        + "ROLLBACK TO attempt;\n"
        + _trigger("app.act", role="PROCEDURE")
        + "ROLLBACK;"
    )
    engine = _inspect(tmp_path, migration=transaction, api=_function("app.changed"))
    first, second = sorted(_sites(engine), key=lambda f: f["location"]["start_line"])
    assert first["node_id"] == "api:app.changed"
    assert (first["location"]["start_line"], first["location"]["end_line"]) == (4, 4)
    assert second["node_id"] is None and second["binding"] == "unresolved"
    assert second["location"]["start_line"] == 6


@pytest.mark.parametrize(
    "decoy",
    [
        "",
        "CREATE PROCEDURE app.changed() LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;",
        "CREATE FUNCTION app.changed(x int) RETURNS int LANGUAGE SQL AS $$ SELECT x; $$;",
        _function("app.changed", "integer"),
        _function("app.changed", "event_trigger"),
        _function("app.changed", '"Trigger"'),
        _function("app.changed", "other.trigger"),
        _function("app.changed", "trigger[]"),
        _function("app.changed", "pg_catalog.trigger ARRAY"),
        _function('app."Changed"'),
        _function("other.changed"),
        _function("changed"),
        _function("app.changed").replace("RETURNS trigger", "RETURNS SETOF trigger"),
    ],
)
def test_ineligible_targets_remain_unresolved(tmp_path: Path, decoy: str) -> None:
    engine = _inspect(tmp_path, app=decoy + "\n" + _trigger("app.changed", role="PROCEDURE"))
    [fact] = _sites(engine)
    assert fact["binding"] == "unresolved" and fact["node_id"] is None
    assert fact["symbol"] == "app.changed" and not fact["reported"]
    assert fact["unresolved"] == ["runtime_activation", "migration_order", "target_selection"]


def test_search_path_and_competing_return_types_are_uncertain(tmp_path: Path) -> None:
    for result, expected in [
        ("trigger", ["api:a.changed", "api:b.changed"]),
        ("int", ["api:a.changed"]),
    ]:
        engine = _inspect(
            tmp_path,
            api=_function("a.changed") + _function("b.changed", result),
            install="SET search_path TO b, a;\n" + _trigger("changed"),
        )
        assert sorted(f["node_id"] for f in _sites(engine)) == expected
        for fact in _sites(engine):
            assert fact["binding"] == "ambiguous"
            assert {"search_path", "target_selection"} <= set(fact["unresolved"])


def test_registration_is_separate_from_routine_declarations(tmp_path: Path) -> None:
    handler = _function("changed")
    site = _trigger("changed").strip()
    for hidden in [
        "-- " + site,
        "/* " + site + " */",
        "SELECT '" + site + "';",
        "DO $body$ BEGIN EXECUTE '" + site + "'; END $body$;",
        "CREATE PROCEDURE deploy() LANGUAGE plpgsql AS $$ BEGIN " + site + " END; $$;",
        site.replace("changed()", "changed("),
        site.replace("changed()", "elsewhere.app.changed()"),
    ]:
        assert not _sites(_inspect(tmp_path, api=handler + hidden)), hidden
    [fact] = _sites(_inspect(tmp_path, api=handler + site.replace("CREATE", "CREATE OR REPLACE")))
    assert fact["node_id"] == "api:changed" and fact["binding"] == "resolved"
    assert "search_path" in fact["unresolved"]


def test_registration_keeps_source_root_identity_across_repeated_detection(tmp_path: Path) -> None:
    roots = []
    for name in ("client", "vendor"):
        path = tmp_path / name
        path.mkdir()
        roots.append(SourceRoot(str(path), name))
    (tmp_path / "client/install.sql").write_text(_trigger("app.changed"))
    (tmp_path / "vendor/install.sql").write_text(_function("app.changed"))
    for local in (False, True):
        if local:
            (tmp_path / "client/api.sql").write_text(_function("app.changed"))
        graph = parse_roots(SourcePolicy(tuple(roots)), "sql")
        for _ in range(2):
            graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
        [fact] = _sites(QueryEngine.from_graph(graph))
        assert fact["source_id"] == "client::install"
        assert fact["node_id"] == ("client::api:app.changed" if local else None)
        assert fact["binding"] == ("resolved" if local else "unresolved")
