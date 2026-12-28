"""Tests for the QueryEngine."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from trailmark import __version__
from trailmark.models import (
    AnnotationKind,
    AssetValue,
    CodeEdge,
    CodeGraph,
    CodeUnit,
    EdgeKind,
    EntrypointKind,
    EntrypointTag,
    ExceptionEvent,
    ExceptionEventKind,
    NodeKind,
    SourceLocation,
    TrustLevel,
    TypeParameter,
    TypeRef,
)
from trailmark.query.api import (
    QueryEngine,
    _annotation_to_dict,
    _edge_to_dict,
    _unit_to_dict,
    detect_languages,
)

_LOC = SourceLocation(file_path="test.py", start_line=1, end_line=10)


def _make_node(
    node_id: str,
    name: str,
    complexity: int | None = None,
    kind: NodeKind = NodeKind.FUNCTION,
) -> CodeUnit:
    return CodeUnit(
        id=node_id,
        name=name,
        kind=kind,
        location=_LOC,
        cyclomatic_complexity=complexity,
    )


def _build_engine() -> QueryEngine:
    """Build a test engine: entry -> handler -> db_query."""
    nodes = {
        "entry": _make_node("entry", "entry", complexity=2),
        "handler": _make_node("handler", "handler", complexity=12),
        "db_query": _make_node("db_query", "db_query", complexity=3),
    }
    edges = [
        CodeEdge(
            source_id="entry",
            target_id="handler",
            kind=EdgeKind.CALLS,
        ),
        CodeEdge(
            source_id="handler",
            target_id="db_query",
            kind=EdgeKind.CALLS,
        ),
    ]
    graph = CodeGraph(
        nodes=nodes,
        edges=edges,
        entrypoints={
            "entry": EntrypointTag(
                kind=EntrypointKind.USER_INPUT,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            ),
        },
        dependencies=["flask", "sqlalchemy"],
    )
    return QueryEngine.from_graph(graph)


@pytest.mark.mutation_fast
def test_legacy_query_language_detection_keeps_the_public_result(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def action(): pass\n")
    (tmp_path / "app.rs").write_text("fn action() {}\n")
    assert detect_languages(str(tmp_path)) == ["python", "rust"]


@pytest.mark.mutation_fast
def test_directory_query_requires_an_explicit_empty_opt_in(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No source files inspected"):
        QueryEngine.from_directory(str(tmp_path))
    assert (
        QueryEngine.from_directory(str(tmp_path), allow_empty=True).summary()["source_files"] == 0
    )


@pytest.mark.mutation_fast
def test_directory_query_keeps_partial_analysis_unless_strict_is_requested(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def broken(:\n    pass\n\ndef intact(): pass\n")
    engine = QueryEngine.from_directory(str(tmp_path))
    assert engine.summary()["source_files"] == 1
    diagnostics = engine.parse_diagnostics()
    assert diagnostics
    assert all(item["kind"] in {"syntax_error", "missing_syntax"} for item in diagnostics)
    assert "app:intact" in engine._store._graph.nodes
    with pytest.raises(ValueError, match="diagnostic"):
        QueryEngine.from_directory(str(tmp_path), strict=True)


@pytest.mark.mutation_fast
def test_query_results_preserve_nonempty_optional_metadata() -> None:
    plain = _make_node("plain", "plain")
    typed = CodeUnit(
        "typed",
        "typed",
        NodeKind.FUNCTION,
        _LOC,
        type_parameters=(TypeParameter("T"),),
        exception_events=(ExceptionEvent(ExceptionEventKind.RAISE, _LOC, "raise_statement"),),
    )
    engine = QueryEngine.from_graph(
        CodeGraph(
            nodes={node.id: node for node in (plain, typed)},
            edges=[CodeEdge("plain", "typed", EdgeKind.CALLS)],
        )
    )
    (caller,) = engine.callers_of("typed")
    assert "type_parameters" not in caller
    assert "exception_events" not in caller
    (callee,) = engine.callees_of("plain")
    callee = json.loads(json.dumps(callee))
    assert callee["type_parameters"] == [
        {"name": "T", "constraints": [], "default": None, "variance": None}
    ]
    assert callee["exception_events"][0]["kind"] == "raise"
    assert callee["exception_events"][0]["location"]["start_line"] == 1


class TestQueryEngineStateAccess:
    @pytest.mark.mutation_fast
    def test_state_queries_resolve_names_and_return_serializable_units(self) -> None:
        function = _make_node("mod:C.update", "update")
        state = _make_node("mod:C.balance", "balance", kind=NodeKind.STATE_VARIABLE)
        engine = QueryEngine.from_graph(
            CodeGraph(
                nodes={function.id: function, state.id: state},
                edges=[
                    CodeEdge(function.id, state.id, k) for k in (EdgeKind.READS, EdgeKind.WRITES)
                ],
            )
        )
        for query in (engine.state_read_by, engine.state_written_by):
            assert [node["id"] for node in query("update")] == [state.id]
            assert query("C.update") == query(function.id)
            assert query("missing") == []
            assert json.loads(json.dumps(query("update")))[0]["kind"] == "state_variable"
        for query in (engine.readers_of, engine.writers_of):
            assert [node["id"] for node in query("balance")] == [function.id]
            assert query("C.balance") == query(state.id)
            assert query("missing") == []
        assert engine.readers_of("update") == []
        assert engine.state_written_by("balance") == []


class TestQueryEngineCallers:
    def test_callers_of(self) -> None:
        engine = _build_engine()
        callers = engine.callers_of("handler")
        assert len(callers) == 1
        assert callers[0]["name"] == "entry"
        assert callers[0]["id"] == "entry"
        assert callers[0]["kind"] == "function"

    @pytest.mark.mutation_fast
    def test_callers_of_missing(self) -> None:
        engine = _build_engine()
        assert engine.callers_of("nonexistent") == []


class TestQueryEngineCallees:
    def test_callees_of(self) -> None:
        engine = _build_engine()
        callees = engine.callees_of("entry")
        assert len(callees) == 1
        assert callees[0]["name"] == "handler"
        assert callees[0]["id"] == "handler"
        assert callees[0]["kind"] == "function"

    @pytest.mark.mutation_fast
    def test_callees_of_missing(self) -> None:
        engine = _build_engine()
        assert engine.callees_of("nonexistent") == []


class TestQueryEnginePaths:
    @pytest.mark.mutation_fast
    def test_selected_edge_kinds_include_reference_paths(self) -> None:
        graph = CodeGraph(
            nodes={f"mod:{n}": _make_node(f"mod:{n}", n) for n in ("entry", "helper", "field")},
            edges=[
                CodeEdge("mod:entry", "mod:helper", EdgeKind.CALLS),
                CodeEdge("mod:helper", "mod:field", EdgeKind.REFERENCES),
                CodeEdge("mod:helper", "mod:field", EdgeKind.REFERENCES),
            ],
        )
        engine = QueryEngine.from_graph(graph)
        assert [n["id"] for n in engine.reachable_from("entry")] == ["mod:helper"]
        assert engine.ancestors_of("field") == []
        assert engine.paths_between("entry", "field") == []
        assert [n["id"] for n in engine.reachable_from("helper", edge_kinds=("references",))] == [
            "mod:field"
        ]
        assert [
            n["id"] for n in engine.ancestors_of("field", edge_kinds=(EdgeKind.REFERENCES,))
        ] == ["mod:helper"]
        mixed = ("calls", EdgeKind.REFERENCES)
        assert [n["id"] for n in engine.reachable_from("entry", edge_kinds=mixed)] == [
            "mod:field",
            "mod:helper",
        ]
        assert [n["id"] for n in engine.ancestors_of("field", edge_kinds=mixed)] == [
            "mod:entry",
            "mod:helper",
        ]
        assert engine.paths_between("entry", "field", max_depth=1, edge_kinds=mixed) == []
        assert engine.paths_between("entry", "field", max_depth=2, edge_kinds=mixed) == [
            ["mod:entry", "mod:helper", "mod:field"]
        ]
        assert engine.paths_between("helper", "field", edge_kinds=("references",)) == [
            ["mod:helper", "mod:field"]
        ]
        for kinds in ((), ("references",)):
            assert engine.reachable_from("missing", edge_kinds=kinds) == []
            assert engine.ancestors_of("missing", edge_kinds=kinds) == []
            assert engine.paths_between("missing", "field", edge_kinds=kinds) == []
            assert engine.paths_between("entry", "missing", edge_kinds=kinds) == []
        assert engine.reachable_from("entry", edge_kinds=()) == []
        assert engine.ancestors_of("helper", edge_kinds=()) == []
        assert engine.paths_between("entry", "helper", edge_kinds=()) == []
        assert engine.paths_between("helper", "helper", edge_kinds=mixed) == []

    @pytest.mark.parametrize("name", ["entry", "missing"])
    def test_selected_edge_kinds_validate_before_name_lookup(self, name: str) -> None:
        engine = _build_engine()
        with pytest.raises(ValueError, match="not-a-kind"):
            engine.reachable_from(name, edge_kinds=("not-a-kind",))
        with pytest.raises(ValueError, match="not-a-kind"):
            engine.ancestors_of(name, edge_kinds=("not-a-kind",))
        with pytest.raises(ValueError, match="not-a-kind"):
            engine.paths_between(name, name, edge_kinds=("not-a-kind",))
        with pytest.raises(ValueError, match="max_depth.*at least 1"):
            engine.paths_between(name, name, max_depth=0, edge_kinds=("references",))

    @pytest.mark.mutation_fast
    def test_depth_in_edges_is_exposed_and_keeps_self_paths_empty(self) -> None:
        engine = _build_engine()
        assert engine.paths_between("entry", "db_query", max_depth=1) == []
        assert engine.paths_between("entry", "db_query", max_depth=2) == [
            ["entry", "handler", "db_query"]
        ]
        assert engine.entrypoint_paths_to("db_query", max_depth=2) == [
            ["entry", "handler", "db_query"]
        ]
        assert engine.paths_between("entry", "entry", max_depth=1) == []

    @pytest.mark.mutation_fast
    @pytest.mark.parametrize("max_depth", [0, -1])
    def test_nonpositive_depth_rejected_for_missing_references(self, max_depth: int) -> None:
        engine = QueryEngine.from_graph(CodeGraph())
        with pytest.raises(ValueError, match="max_depth.*at least 1"):
            engine.paths_between("missing", "missing", max_depth=max_depth)
        with pytest.raises(ValueError, match="max_depth.*at least 1"):
            engine.entrypoint_paths_to("missing", max_depth=max_depth)
        with pytest.raises(ValueError, match="max_depth.*at least 1"):
            engine.connect_subgraphs("missing", "missing", max_depth=max_depth)

    def test_facade_reachability_lists_are_sorted_by_id(self) -> None:
        ids = ["source", "z", "a", "sink"]
        graph = CodeGraph(
            nodes={node_id: _make_node(node_id, node_id) for node_id in ids},
            edges=[
                CodeEdge("source", "z", EdgeKind.CALLS),
                CodeEdge("source", "a", EdgeKind.CALLS),
                CodeEdge("a", "sink", EdgeKind.CALLS),
                CodeEdge("z", "sink", EdgeKind.CALLS),
            ],
        )
        engine = QueryEngine.from_graph(graph)
        assert [node["id"] for node in engine.reachable_from("source")] == ["a", "sink", "z"]
        assert [node["id"] for node in engine.ancestors_of("sink")] == ["a", "source", "z"]

    def test_paths_between(self) -> None:
        engine = _build_engine()
        paths = engine.paths_between("entry", "db_query")
        assert len(paths) == 1
        assert paths[0] == ["entry", "handler", "db_query"]

    def test_paths_direct(self) -> None:
        engine = _build_engine()
        paths = engine.paths_between("entry", "handler")
        assert len(paths) == 1
        assert paths[0] == ["entry", "handler"]

    def test_paths_missing_src(self) -> None:
        engine = _build_engine()
        assert engine.paths_between("zzz", "db_query") == []

    def test_paths_missing_dst(self) -> None:
        engine = _build_engine()
        assert engine.paths_between("entry", "zzz") == []

    def test_paths_both_missing(self) -> None:
        engine = _build_engine()
        assert engine.paths_between("zzz", "yyy") == []

    def test_paths_no_reverse(self) -> None:
        engine = _build_engine()
        assert engine.paths_between("db_query", "entry") == []


class TestQueryEngineSubgraphs:
    @pytest.mark.mutation_fast
    def test_stale_members_are_omitted_from_queries_and_export(self) -> None:
        node = CodeUnit(id="real", name="real", kind=NodeKind.FUNCTION, location=_LOC)
        graph = CodeGraph(nodes={node.id: node}, subgraphs={"left": {"ghost"}, "right": {"ghost"}})
        engine = QueryEngine.from_graph(graph)
        assert engine.subgraph("left") == []
        assert engine.connect_subgraphs("left", "right") == []
        assert json.loads(engine.to_json())["subgraphs"] == {"left": [], "right": []}
        graph.subgraphs["left"].add("real")
        graph.subgraphs["right"].add("real")
        assert engine.connect_subgraphs("left", "right") == [["real"]]
        assert [node["id"] for node in engine.subgraph("left")] == ["real"]

    @pytest.mark.mutation_fast
    def test_subgraph_edges(self) -> None:
        nodes = {
            "a": _make_node("a", "a"),
            "b": _make_node("b", "b"),
            "c": _make_node("c", "c"),
        }
        graph = CodeGraph(
            nodes=nodes,
            edges=[
                CodeEdge("a", "b", EdgeKind.CALLS),
                CodeEdge("b", "c", EdgeKind.CALLS),
            ],
            subgraphs={"pair": {"a", "b"}},
        )
        engine = QueryEngine.from_graph(graph)

        edges = engine.subgraph_edges("pair")
        assert edges == [
            {
                "source": "a",
                "target": "b",
                "kind": "calls",
                "confidence": "certain",
            }
        ]

    def test_connect_subgraphs_with_bridge_edges(self) -> None:
        nodes = {
            "src": _make_node("src", "src"),
            "proxy": _make_node("proxy", "proxy"),
            "resolved": _make_node("resolved", "resolved"),
            "bin": _make_node("bin", "bin"),
        }
        graph = CodeGraph(
            nodes=nodes,
            edges=[
                CodeEdge("src", "proxy", EdgeKind.CALLS),
                CodeEdge("proxy", "resolved", EdgeKind.RESOLVES_TO),
                CodeEdge("resolved", "bin", EdgeKind.CORRESPONDS_TO),
            ],
            subgraphs={"source": {"src"}, "binary": {"bin"}},
        )
        engine = QueryEngine.from_graph(graph)

        assert engine.connect_subgraphs("source", "binary") == []
        assert engine.connect_subgraphs(
            "source",
            "binary",
            edge_kinds=("calls", "resolves_to", "corresponds_to"),
        ) == [["src", "proxy", "resolved", "bin"]]


class TestQueryEngineCallResolution:
    @pytest.mark.mutation_fast
    def test_counts_call_sites_separately_from_targets_and_preserves_locations(self) -> None:
        nodes = {name: _make_node(name, name) for name in ("mod:entry", "mod:other", "mod:helper")}
        sites = [
            CodeEdge("mod:entry", "a.unwrap", EdgeKind.CALLS, location=_LOC),
            CodeEdge("mod:entry", "a.unwrap", EdgeKind.CALLS, location=_LOC),
            CodeEdge("mod:other", "b.unwrap", EdgeKind.CALLS),
            CodeEdge("mod:entry", "a.expect", EdgeKind.CALLS),
            CodeEdge("mod:entry", "mod:helper", EdgeKind.CALLS),
            CodeEdge("mod:entry", "unknown_type", EdgeKind.TYPE_USES),
        ]
        engine = QueryEngine.from_graph(CodeGraph(nodes=nodes, edges=sites))
        assert engine.call_resolution() == {
            "call_sites": 5,
            "resolved_call_sites": 1,
            "unresolved_call_sites": 4,
            "unresolved_targets": 3,
            "affected_callers": 2,
            "unresolved_by_callee": [
                {"callee": "unwrap", "call_sites": 3, "targets": 2},
                {"callee": "expect", "call_sites": 1, "targets": 1},
            ],
        }
        rows = engine.unresolved_calls("mod:entry")
        assert len(rows) == 3
        assert rows[0]["location"] == {
            "file_path": "test.py",
            "start_line": 1,
            "end_line": 10,
            "start_col": None,
            "end_col": None,
        }
        assert rows[2]["location"] is None
        assert rows[0]["raw_target"] == "a.unwrap"
        assert rows[0]["confidence"] == "certain"
        assert engine.unresolved_calls("missing") == []
        assert engine.unresolved_calls("mod:helper") == []
        assert json.loads(json.dumps(engine.call_resolution())) == engine.call_resolution()

    def test_raw_targets_are_taken_from_each_edge_when_proxy_ids_collide(self) -> None:
        source = _make_node("mod:f", "f")
        engine = QueryEngine.from_graph(
            CodeGraph(
                nodes={source.id: source},
                edges=[
                    CodeEdge(source.id, "a-b.unwrap", EdgeKind.CALLS),
                    CodeEdge(source.id, "a_b.unwrap", EdgeKind.CALLS),
                ],
            )
        )
        assert {row["raw_target"] for row in engine.unresolved_calls()} == {
            "a-b.unwrap",
            "a_b.unwrap",
        }

    def test_empty_graph_has_no_calls(self) -> None:
        report = QueryEngine.from_graph(CodeGraph()).call_resolution()
        assert report == {
            "call_sites": 0,
            "resolved_call_sites": 0,
            "unresolved_call_sites": 0,
            "unresolved_targets": 0,
            "affected_callers": 0,
            "unresolved_by_callee": [],
        }


class TestQueryEngineTypes:
    @pytest.mark.mutation_fast
    def test_generic_parameters(self) -> None:
        node = CodeUnit(
            id="mod:Box",
            name="Box",
            kind=NodeKind.CLASS,
            location=_LOC,
            type_parameters=(TypeParameter(name="T", constraints=(TypeRef(name="Sized"),)),),
        )
        engine = QueryEngine.from_graph(CodeGraph(nodes={"mod:Box": node}))

        assert engine.generic_parameters("Box") == [
            {
                "name": "T",
                "constraints": [{"name": "Sized", "module": None, "generic_args": []}],
                "default": None,
                "variance": None,
            }
        ]

    @pytest.mark.mutation_fast
    def test_type_references(self) -> None:
        node = CodeUnit(
            id="mod:make_box",
            name="make_box",
            kind=NodeKind.FUNCTION,
            location=_LOC,
            return_type=TypeRef(name="Box", generic_args=(TypeRef(name="int"),)),
        )
        engine = QueryEngine.from_graph(CodeGraph(nodes={"mod:make_box": node}))

        assert engine.type_references("make_box") == [
            {
                "name": "Box",
                "module": None,
                "generic_args": [
                    {"name": "int", "module": None, "generic_args": []},
                ],
            },
            {"name": "int", "module": None, "generic_args": []},
        ]


class TestQueryEngineAttackSurface:
    @pytest.mark.mutation_fast
    def test_attack_surface_exact(self) -> None:
        engine = _build_engine()
        surface = engine.attack_surface()
        assert len(surface) == 1
        ep = surface[0]
        assert ep["node_id"] == "entry"
        assert ep["trust_level"] == "untrusted_external"
        assert ep["kind"] == "user_input"
        assert ep["asset_value"] == AssetValue.LOW.value
        assert ep["asset_value"] == "low"
        assert ep["description"] is None
        assert set(ep.keys()) == {
            "node_id",
            "trust_level",
            "kind",
            "asset_value",
            "description",
        }

    def test_attack_surface_with_description(self) -> None:
        """Verify description is included when set."""
        nodes = {"ep": _make_node("ep", "ep")}
        graph = CodeGraph(
            nodes=nodes,
            edges=[],
            entrypoints={
                "ep": EntrypointTag(
                    kind=EntrypointKind.API,
                    trust_level=TrustLevel.TRUSTED_INTERNAL,
                    description="REST endpoint",
                ),
            },
        )
        engine = QueryEngine.from_graph(graph)
        surface = engine.attack_surface()
        assert len(surface) == 1
        ep = surface[0]
        assert ep["node_id"] == "ep"
        assert ep["trust_level"] == "trusted_internal"
        assert ep["kind"] == "api"
        assert ep["description"] == "REST endpoint"

    def test_attack_surface_empty(self) -> None:
        """No entrypoints means empty list."""
        graph = CodeGraph(
            nodes={"a": _make_node("a", "a")},
            edges=[],
        )
        engine = QueryEngine.from_graph(graph)
        assert engine.attack_surface() == []


@pytest.mark.mutation_fast
def test_call_structure_queries_preserve_graph_and_return_independent_json() -> None:
    ids = ("a:f", "b:g")
    graph = CodeGraph(
        nodes={key: _make_node(key, key[-1], complexity=4) for key in ids},
        edges=[CodeEdge(s, t, EdgeKind.CALLS) for s, t in [ids, ids[::-1]]],
    )
    engine = QueryEngine.from_graph(graph)
    original = engine.to_json()
    report = engine.call_structure()
    assert json.loads(json.dumps(report)) == report
    calls = [{"source": "a:f", "target": "b:g"}, {"source": "b:g", "target": "a:f"}]
    assert (
        report["recursive_groups"]
        == engine.recursive_groups()
        == [{"members": ["a:f", "b:g"], "calls": calls}]
    )
    assert (
        report["module_cycles"]
        == engine.module_cycles()
        == [{"members": ["a", "b"], "calls": calls}]
    )
    assert report["resolved_call_pairs"] == 2
    assert report["functions"] == engine.call_metrics()
    assert [row["node_id"] for row in report["functions"]] == list(ids)
    assert report["functions"][0] == {
        "node_id": "a:f",
        "module_id": "a",
        "location": vars(_LOC),
        "cyclomatic_complexity": 4,
        "caller_count": 1,
        "callee_count": 1,
        "self_recursive": False,
    }
    report["functions"][0]["location"]["start_line"] = 999
    report["module_cycles"][0]["members"].pop()
    report["recursive_groups"][0]["calls"].clear()
    assert engine.to_json() == original
    assert engine.call_structure() != report
    assert engine.call_metrics()[0]["location"]["start_line"] == 1
    assert engine.module_cycles()[0]["members"] == ["a", "b"]
    assert engine.recursive_groups()[0]["calls"] == calls


@pytest.mark.mutation_fast
def test_empty_call_structure() -> None:
    assert QueryEngine.from_graph(CodeGraph()).call_structure() == {
        "resolved_call_pairs": 0,
        "functions": [],
        "recursive_groups": [],
        "module_cycles": [],
    }


class TestQueryEngineComplexity:
    @pytest.mark.mutation_fast
    def test_complexity_hotspots(self) -> None:
        engine = _build_engine()
        hotspots = engine.complexity_hotspots(threshold=10)
        assert len(hotspots) == 1
        assert hotspots[0]["name"] == "handler"
        assert hotspots[0]["cyclomatic_complexity"] == 12

    @pytest.mark.mutation_fast
    def test_complexity_multiple_sorted(self) -> None:
        """Multiple hotspots should be sorted descending."""
        nodes = {
            "a": _make_node("a", "a", complexity=5),
            "b": _make_node("b", "b", complexity=15),
            "c": _make_node("c", "c", complexity=10),
        }
        graph = CodeGraph(nodes=nodes, edges=[])
        engine = QueryEngine.from_graph(graph)
        hotspots = engine.complexity_hotspots(threshold=4)
        assert len(hotspots) == 3
        complexities = [h["cyclomatic_complexity"] for h in hotspots]
        assert complexities == [15, 10, 5]
        # Verify names match
        assert hotspots[0]["name"] == "b"
        assert hotspots[1]["name"] == "c"
        assert hotspots[2]["name"] == "a"

    def test_complexity_none_excluded(self) -> None:
        """Nodes with None complexity should not be included."""
        nodes = {
            "a": _make_node("a", "a", complexity=None),
            "b": _make_node("b", "b", complexity=10),
        }
        graph = CodeGraph(nodes=nodes, edges=[])
        engine = QueryEngine.from_graph(graph)
        hotspots = engine.complexity_hotspots(threshold=5)
        assert len(hotspots) == 1
        assert hotspots[0]["name"] == "b"

    def test_no_hotspots(self) -> None:
        engine = _build_engine()
        assert engine.complexity_hotspots(threshold=100) == []

    def test_complexity_default_threshold(self) -> None:
        """Default threshold is 10."""
        engine = _build_engine()
        hotspots = engine.complexity_hotspots()
        assert len(hotspots) == 1
        assert hotspots[0]["cyclomatic_complexity"] == 12


class TestQueryEngineSummary:
    def test_source_coverage_and_empty_input(self, tmp_path: Path) -> None:
        (tmp_path / "app.rs").write_text("fn main() {}")
        with pytest.raises(ValueError, match="No source files inspected"):
            QueryEngine.from_directory(str(tmp_path))
        assert (
            QueryEngine.from_directory(str(tmp_path), allow_empty=True).summary()["source_files"]
            == 0
        )
        engine = QueryEngine.from_directory(str(tmp_path), "python,rust")
        summary = engine.summary()
        assert summary["languages"] == ["python", "rust"]
        assert summary["source_files"] == 1
        assert summary["source_file_counts"] == {"python": 0, "rust": 1}
        summary["source_file_counts"]["rust"] = 99
        summary["languages"].clear()
        assert engine.summary()["source_file_counts"] == {"python": 0, "rust": 1}
        assert json.loads(engine.to_json())["summary"]["languages"] == ["python", "rust"]

    def test_dependencies_result_is_a_copy(self) -> None:
        engine = _build_engine()
        engine.summary()["dependencies"].append("outside")
        assert engine.summary()["dependencies"] == ["flask", "sqlalchemy"]

    @pytest.mark.mutation_fast
    def test_summary_exact(self) -> None:
        engine = _build_engine()
        s = engine.summary()
        assert s["total_nodes"] == 3
        assert s["functions"] == 3
        assert s["classes"] == 0
        assert s["proxies"] == 0
        assert s["call_edges"] == 2
        assert s["dependencies"] == ["flask", "sqlalchemy"]
        assert s["entrypoints"] == 1
        assert set(s.keys()) == {
            "total_nodes",
            "functions",
            "classes",
            "proxies",
            "call_edges",
            "dependencies",
            "entrypoints",
            "languages",
            "source_files",
            "source_file_counts",
            "parse_diagnostics",
        }

    def test_summary_with_classes(self) -> None:
        """Verify classes are counted separately from functions."""
        nodes = {
            "f": _make_node("f", "f", kind=NodeKind.FUNCTION),
            "c": _make_node("c", "c", kind=NodeKind.CLASS),
            "m": _make_node("m", "m", kind=NodeKind.METHOD),
        }
        graph = CodeGraph(nodes=nodes, edges=[])
        engine = QueryEngine.from_graph(graph)
        s = engine.summary()
        assert s["total_nodes"] == 3
        assert s["functions"] == 2  # function + method
        assert s["classes"] == 1

    def test_summary_methods_counted_as_functions(self) -> None:
        """Methods should count in the functions total."""
        nodes = {
            "m": _make_node("m", "m", kind=NodeKind.METHOD),
        }
        graph = CodeGraph(nodes=nodes, edges=[])
        engine = QueryEngine.from_graph(graph)
        s = engine.summary()
        assert s["functions"] == 1
        assert s["classes"] == 0

    def test_summary_only_calls_counted(self) -> None:
        """Only CALLS edges should be in call_edges count."""
        nodes = {
            "a": _make_node("a", "a"),
            "b": _make_node("b", "b"),
        }
        edges = [
            CodeEdge(
                source_id="a",
                target_id="b",
                kind=EdgeKind.CALLS,
            ),
            CodeEdge(
                source_id="a",
                target_id="b",
                kind=EdgeKind.CONTAINS,
            ),
        ]
        graph = CodeGraph(nodes=nodes, edges=edges)
        engine = QueryEngine.from_graph(graph)
        s = engine.summary()
        assert s["call_edges"] == 1


class TestToJson:
    def test_to_json_structure(self) -> None:
        engine = _build_engine()
        data = json.loads(engine.to_json())
        assert set(data.keys()) == {
            "trailmark_version",
            "schema_version",
            "language",
            "root_path",
            "summary",
            "nodes",
            "edges",
            "subgraphs",
        }
        assert len(data["nodes"]) == 3
        assert len(data["edges"]) == 2

    def test_to_json_provenance(self) -> None:
        data = json.loads(_build_engine().to_json())
        assert data["trailmark_version"] == __version__
        assert data["schema_version"] == 1

    def test_to_json_edge_dict_exact(self) -> None:
        """Each edge dict must have exact keys and values."""
        engine = _build_engine()
        data = json.loads(engine.to_json())
        for edge in data["edges"]:
            assert set(edge.keys()) == {
                "source",
                "target",
                "kind",
                "confidence",
            }
            assert edge["kind"] == "calls"
            assert edge["confidence"] == "certain"
        # Verify specific source/target
        sources = {e["source"] for e in data["edges"]}
        targets = {e["target"] for e in data["edges"]}
        assert "entry" in sources
        assert "handler" in sources
        assert "handler" in targets
        assert "db_query" in targets

    def test_to_json_node_dict_exact(self) -> None:
        """Each node dict must have kind as string value."""
        engine = _build_engine()
        data = json.loads(engine.to_json())
        for nid, node in data["nodes"].items():
            assert node["kind"] == "function"
            assert node["name"] == nid
            assert node["id"] == nid

    def test_to_json_language_and_root(self) -> None:
        """Language and root_path must be in output."""
        engine = _build_engine()
        data = json.loads(engine.to_json())
        assert data["language"] is not None
        assert "root_path" in data

    def test_to_json_summary_embedded(self) -> None:
        """Summary in JSON should match standalone summary."""
        engine = _build_engine()
        data = json.loads(engine.to_json())
        standalone = engine.summary()
        assert data["summary"]["total_nodes"] == standalone["total_nodes"]
        assert data["summary"]["functions"] == standalone["functions"]
        assert data["summary"]["call_edges"] == standalone["call_edges"]

    def test_to_json_indent_default(self) -> None:
        """Default indent is 2."""
        engine = _build_engine()
        output = engine.to_json()
        # Should be indented with 2 spaces
        assert "\n  " in output

    def test_to_json_indent_custom(self) -> None:
        engine = _build_engine()
        output = engine.to_json(indent=4)
        assert "\n    " in output

    def test_to_json_roundtrip(self) -> None:
        """JSON output should be valid and parseable."""
        engine = _build_engine()
        text = engine.to_json()
        data = json.loads(text)
        assert isinstance(data, dict)


class TestUnitToDict:
    def test_unit_to_dict_keys(self) -> None:
        """_unit_to_dict should include kind as string."""
        node = _make_node("x", "x", complexity=5)
        d = _unit_to_dict(node)
        assert d["id"] == "x"
        assert d["name"] == "x"
        assert d["kind"] == "function"
        assert d["cyclomatic_complexity"] == 5

    def test_unit_to_dict_class(self) -> None:
        node = _make_node("c", "c", kind=NodeKind.CLASS)
        d = _unit_to_dict(node)
        assert d["kind"] == "class"

    def test_unit_to_dict_method(self) -> None:
        node = _make_node("m", "m", kind=NodeKind.METHOD)
        d = _unit_to_dict(node)
        assert d["kind"] == "method"


class TestEdgeToDict:
    @pytest.mark.mutation_fast
    @pytest.mark.parametrize("kind", [EdgeKind.READS, EdgeKind.WRITES, EdgeKind.REFERENCES])
    def test_optional_occurrence_location(self, kind: EdgeKind) -> None:
        edge = CodeEdge("a", "b", kind, location=_LOC)
        assert _edge_to_dict(edge)["location"] == {
            "file_path": "test.py",
            "start_line": 1,
            "end_line": 10,
            "start_col": None,
            "end_col": None,
        }
        assert "location" not in _edge_to_dict(CodeEdge("a", "b", kind))

    def test_edge_to_dict_calls(self) -> None:
        edge = CodeEdge(
            source_id="a",
            target_id="b",
            kind=EdgeKind.CALLS,
        )
        d = _edge_to_dict(edge)
        assert d == {
            "source": "a",
            "target": "b",
            "kind": "calls",
            "confidence": "certain",
        }

    def test_edge_to_dict_contains(self) -> None:
        edge = CodeEdge(
            source_id="mod",
            target_id="func",
            kind=EdgeKind.CONTAINS,
        )
        d = _edge_to_dict(edge)
        assert d["source"] == "mod"
        assert d["target"] == "func"
        assert d["kind"] == "contains"
        assert d["confidence"] == "certain"

    def test_edge_to_dict_inherits(self) -> None:
        from trailmark.models.edges import EdgeConfidence

        edge = CodeEdge(
            source_id="child",
            target_id="parent",
            kind=EdgeKind.INHERITS,
            confidence=EdgeConfidence.INFERRED,
        )
        d = _edge_to_dict(edge)
        assert d["source"] == "child"
        assert d["target"] == "parent"
        assert d["kind"] == "inherits"
        assert d["confidence"] == "inferred"

    def test_edge_to_dict_keys_exact(self) -> None:
        edge = CodeEdge(
            source_id="x",
            target_id="y",
            kind=EdgeKind.CALLS,
        )
        d = _edge_to_dict(edge)
        assert set(d.keys()) == {"source", "target", "kind", "confidence"}


class TestAnnotationToDict:
    @pytest.mark.mutation_fast
    def test_annotation_to_dict(self) -> None:
        from trailmark.models import Annotation

        ann = Annotation(
            kind=AnnotationKind.ASSUMPTION,
            description="x > 0",
            source="llm",
        )
        d = _annotation_to_dict(ann)
        assert d == {
            "kind": "assumption",
            "description": "x > 0",
            "source": "llm",
        }

    def test_annotation_to_dict_keys_exact(self) -> None:
        from trailmark.models import Annotation

        ann = Annotation(
            kind=AnnotationKind.PRECONDITION,
            description="test",
            source="manual",
        )
        d = _annotation_to_dict(ann)
        assert set(d.keys()) == {"kind", "description", "source"}


class TestQueryEngineAnnotate:
    @pytest.mark.mutation_fast
    def test_candidates_require_a_separate_query(self, tmp_path: Path) -> None:
        path = tmp_path / "app.rs"
        path.write_text(
            "#[cfg_attr(verify, requires(x > 0))]\nfn maybe(x:i32) {}\n"
            "#[kani::requires(x > 0)]\nfn known(x:i32) {}\n"
        )
        engine = QueryEngine.from_directory(str(tmp_path), language="rust")
        (confirmed,) = engine.nodes_with_annotation(AnnotationKind.PRECONDITION)
        assert confirmed["id"] == "app:known"
        (candidate,) = engine.nodes_with_annotation(AnnotationKind.CONTRACT_CANDIDATE)
        assert candidate["id"] == "app:maybe"
        assert engine.annotations_of("maybe", AnnotationKind.PRECONDITION) == []
        assert engine.check_preconditions("known") == engine.check_preconditions("maybe") == []
        clauses = engine.annotations_of("maybe")
        assert clauses == [
            {
                "kind": "contract_candidate",
                "description": "requires(x > 0)",
                "source": "parser:rust",
                "possible_kind": "precondition",
                "confidence": "uncertain",
                "keyword": "requires",
                "guards": ["verify"],
                "location": {
                    "file_path": str(path),
                    "start_line": 1,
                    "end_line": 1,
                    "start_col": 19,
                    "end_col": 34,
                },
            }
        ]
        assert json.loads(json.dumps(clauses)) == clauses
        assert engine.annotations_of("missing") == []

    @pytest.mark.mutation_fast
    def test_contract_on_a_separate_verus_signature(self, tmp_path: Path) -> None:
        path = tmp_path / "sample.rs"
        path.write_text(
            "verus! {\n    axiom fn read(x: int) requires x > 0;\n    fn read(x: int) { }\n}\n"
        )
        engine = QueryEngine.from_directory(str(tmp_path), language="rust")
        (owner,) = engine.nodes_with_annotation(AnnotationKind.PRECONDITION)
        assert owner["kind"] == "specification"
        assert owner["id"] == "sample:read#specification"
        assert engine.annotations_of("read") == []
        (clause,) = engine.annotations_of(owner["id"])
        assert clause["source"] == "parser:verus"
        assert clause["description"] == "requires x > 0"
        assert clause["location"]["file_path"] == str(path)
        assert clause["location"]["start_line"] == 2

    @pytest.mark.mutation_fast
    def test_qualified_declaration_wins_over_materialized_proxy(self) -> None:
        graph = CodeGraph(
            nodes={
                "mod:Auth.check": CodeUnit(
                    id="mod:Auth.check",
                    name="check",
                    kind=NodeKind.METHOD,
                    location=_LOC,
                    return_type=TypeRef("bool"),
                ),
                "mod:verify": _make_node("mod:verify", "verify"),
            },
            edges=[
                CodeEdge("mod:Auth.check", "mod:verify", EdgeKind.CALLS),
                CodeEdge("mod:verify", "Auth.check", EdgeKind.CALLS),
            ],
        )
        engine = QueryEngine.from_graph(graph)

        assert [node["id"] for node in engine.callees_of("Auth.check")] == ["mod:verify"]
        assert engine.type_references("Auth.check") == [
            {"name": "bool", "module": None, "generic_args": []}
        ]
        assert engine.annotate("Auth.check", AnnotationKind.AUDIT_NOTE, "reviewed")
        assert "mod:Auth.check" in graph.annotations
        assert "proxy.unresolved:Auth.check" not in graph.annotations
        assert engine.callees_of("proxy.unresolved:Auth.check") == []

    def test_annotate_existing_node(self) -> None:
        engine = _build_engine()
        result = engine.annotate(
            "handler",
            AnnotationKind.ASSUMPTION,
            "input is sanitized",
            source="llm",
        )
        assert result is True

    @pytest.mark.mutation_fast
    def test_annotate_nonexistent_node(self) -> None:
        engine = _build_engine()
        result = engine.annotate(
            "nonexistent",
            AnnotationKind.ASSUMPTION,
            "test",
        )
        assert result is False

    @pytest.mark.mutation_fast
    def test_annotate_default_source(self) -> None:
        engine = _build_engine()
        engine.annotate(
            "handler",
            AnnotationKind.ASSUMPTION,
            "test",
        )
        anns = engine.annotations_of("handler")
        assert anns[0]["source"] == "manual"


class TestQueryEngineAnnotationsOf:
    def test_annotations_of_with_data(self) -> None:
        engine = _build_engine()
        engine.annotate(
            "handler",
            AnnotationKind.ASSUMPTION,
            "input is sanitized",
            source="llm",
        )
        anns = engine.annotations_of("handler")
        assert len(anns) == 1
        assert anns[0]["kind"] == "assumption"
        assert anns[0]["description"] == "input is sanitized"
        assert anns[0]["source"] == "llm"
        assert set(anns[0].keys()) == {"kind", "description", "source"}

    @pytest.mark.mutation_fast
    def test_annotations_of_filtered_by_kind(self) -> None:
        engine = _build_engine()
        engine.annotate("handler", AnnotationKind.ASSUMPTION, "a")
        engine.annotate("handler", AnnotationKind.INVARIANT, "b")
        anns = engine.annotations_of(
            "handler",
            kind=AnnotationKind.ASSUMPTION,
        )
        assert len(anns) == 1
        assert anns[0]["kind"] == "assumption"

    @pytest.mark.mutation_fast
    def test_annotations_of_nonexistent(self) -> None:
        engine = _build_engine()
        assert engine.annotations_of("nonexistent") == []

    def test_annotations_of_empty(self) -> None:
        engine = _build_engine()
        assert engine.annotations_of("handler") == []


class TestQueryEngineClearAnnotations:
    @pytest.mark.mutation_fast
    def test_clear_all(self) -> None:
        engine = _build_engine()
        engine.annotate("handler", AnnotationKind.ASSUMPTION, "a")
        engine.annotate("handler", AnnotationKind.INVARIANT, "b")
        assert engine.clear_annotations("handler") is True
        assert engine.annotations_of("handler") == []

    def test_clear_by_kind(self) -> None:
        engine = _build_engine()
        engine.annotate("handler", AnnotationKind.ASSUMPTION, "a")
        engine.annotate("handler", AnnotationKind.INVARIANT, "b")
        result = engine.clear_annotations(
            "handler",
            kind=AnnotationKind.ASSUMPTION,
        )
        assert result is True
        anns = engine.annotations_of("handler")
        assert len(anns) == 1
        assert anns[0]["kind"] == "invariant"

    @pytest.mark.mutation_fast
    def test_clear_nonexistent_node(self) -> None:
        engine = _build_engine()
        assert engine.clear_annotations("nonexistent") is False


class TestQueryEngineFromDirectory:
    def test_from_directory(self) -> None:
        engine = QueryEngine.from_directory("src/trailmark/models")
        s = engine.summary()
        assert s["total_nodes"] > 5
        assert s["classes"] > 0


@pytest.mark.mutation_fast
def test_candidate_evidence_preserves_unknowns_and_name_resolution() -> None:
    from trailmark.models.entrypoints import EntrypointEvidence

    engine = _build_engine()
    fact = EntrypointEvidence(
        "handler",
        "reference",
        "callback",
        SourceLocation("test.py", 2, 2),
        unresolved=("dispatch",),
    )
    engine.add_entrypoint_evidence(fact)
    facts = engine.entrypoint_evidence("handler")
    assert facts[0]["unresolved"] == ["dispatch"]
    assert facts[0]["reported"] is False
    assert engine.entrypoint_candidates("handler") == facts
    assert engine.entrypoint_candidates("missing") == []
    assert json.loads(engine.to_json())["entrypoint_evidence"] == facts


@pytest.mark.mutation_fast
def test_exception_events_resolve_names_and_return_detached_json_data() -> None:
    from dataclasses import replace

    from trailmark.models import ExceptionEvent, ExceptionEventKind

    event = ExceptionEvent(
        ExceptionEventKind.HANDLER,
        _LOC,
        "catch_clause",
        types=(TypeRef("Bad"),),
        protected_region=_LOC,
    )
    unit = replace(_make_node("mod:f", "f"), exception_events=(event,))
    engine = QueryEngine.from_graph(CodeGraph(nodes={unit.id: unit}))
    result = engine.exception_events("f")
    assert json.loads(json.dumps(result))[0]["kind"] == "handler"
    result[0]["types"][0]["name"] = "Changed"
    assert engine.exception_events(unit.id)[0]["types"][0]["name"] == "Bad"
    assert engine.exception_events("missing") == []
    assert engine.functions_that_raise("Bad") == []
