"""Caller inventories expose evidence and uncertainty without attesting completeness."""

from __future__ import annotations

import inspect
import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from trailmark.models import (
    CallerCandidate,
    CallerInventory,
    CallerSite,
    CodeEdge,
    EdgeConfidence,
    EdgeKind,
    EntrypointKind,
    EntrypointTag,
    NodeKind,
    NodeOrigin,
    SourceLocation,
)
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(tmp_path: Path) -> QueryEngine:
    (tmp_path / "app.py").write_text(
        "def target(value): return value\ndef other(value): return value\n"
        "def caller(fn, value):\n    target(value)\n    fn(value)\n    other(value)\n"
    )
    return QueryEngine.from_directory(str(tmp_path))


def test_incoming_confidence_references_and_source_evidence_remain_separate(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    call = next(
        edge
        for edge in graph.edges
        if edge.target_id == "app:target" and edge.kind == EdgeKind.CALLS
    )
    graph.edges.append(replace(call, confidence=EdgeConfidence.INFERRED))
    reference = replace(call, kind=EdgeKind.REFERENCES, confidence=EdgeConfidence.UNCERTAIN)
    graph.edges.append(reference)
    engine._store.rebuild_index()
    result = engine.caller_inventory("target")
    assert result["node_id"] == "app:target"
    assert [row["edge"]["confidence"] for row in result["incoming"]] == ["certain", "inferred"]
    assert all(row["edge"]["kind"] == "calls" for row in result["incoming"])
    assert result["references"][0]["kind"] == "references"
    assert result["references"][0]["confidence"] == "uncertain"
    site = result["incoming"][0]
    assert site["call_site_id"] == engine.call_sites("caller")[0]["id"]
    assert site["call_site"]["syntax"] == "target(value)"
    assert site["call_site"]["arguments"][0]["expression"] == "value"
    assert site["call_site"]["location"]["start_line"] == 4
    assert {row["call_site"]["syntax"] for row in result["candidates"]} == {"fn(value)"}
    assert result["candidates"][0]["reasons"] == ["dynamic_callee"]
    assert result["entrypoint"] is result["visibility"] is None
    json.dumps(result)
    model = engine._store.caller_inventory("app:target")
    assert isinstance(model, CallerInventory) and isinstance(model.incoming[0], CallerSite)
    assert isinstance(model.candidates[0], CallerCandidate)
    assert graph.caller_inventory("app:target") == model


def test_missing_call_site_and_deferred_evidence_are_retained(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    original = engine._store.call_sites("app:caller")[0]
    graph.call_sites[original.id] = replace(original, execution="deferred")
    graph.edges = [
        replace(edge, attributes=(("deferred", True),)) if edge.target_id == "app:target" else edge
        for edge in graph.edges
    ]
    row = engine.caller_inventory("target")["incoming"][0]
    assert row["call_site"]["execution"] == "deferred"
    assert row["edge"]["attributes"] == [["deferred", True]]
    graph.call_sites.pop(original.id)
    row = engine.caller_inventory("target")["incoming"][0]
    assert row["call_site_id"] is row["call_site"] is None
    assert row["edge"]["source_id"] == "app:caller"
    assert row["edge"]["location"]["start_line"] == 4


def test_unbound_name_match_and_known_other_bindings_are_distinguished(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    site = engine._store.call_sites("app:caller")[0]
    graph.edges = [
        edge
        for edge in graph.edges
        if not (edge.kind == EdgeKind.CALLS and edge.target_id == "app:target")
    ]
    candidate = next(
        row
        for row in engine.caller_inventory("target")["candidates"]
        if row["call_site_id"] == site.id
    )
    assert candidate["reasons"] == ["name_match"]
    other = replace(site, syntax="other(target)")
    graph.call_sites[site.id] = other
    assert all(
        row["call_site_id"] != site.id for row in engine.caller_inventory("target")["candidates"]
    )
    graph.call_sites[site.id] = replace(site, syntax="target(value)")
    graph.edges.append(CodeEdge("app:caller", "app:other", EdgeKind.CALLS, location=site.location))
    assert all(
        row["call_site_id"] != site.id for row in engine.caller_inventory("target")["candidates"]
    )
    graph.edges[-1] = replace(graph.edges[-1], confidence=EdgeConfidence.UNCERTAIN)
    assert any(
        row["call_site_id"] == site.id for row in engine.caller_inventory("target")["candidates"]
    )


@pytest.mark.parametrize(
    ("language", "suffix", "source", "expected"),
    [
        (
            "python",
            "py",
            'def target(value): return value\ndef caller(obj): getattr(obj, "target")(1)\n',
            {"getattr"},
        ),
        (
            "javascript",
            "js",
            "function target(v) {} function caller(fn) { fn.apply(null, [1]); "
            "fn.call(null, 1); Reflect.apply(fn, null, [1]); }",
            {"apply", "call", "Reflect.apply"},
        ),
        (
            "typescript",
            "ts",
            "function target(v: unknown) {} function caller(fn: any) { fn.apply(null, [1]); "
            "fn.call(null, 1); Reflect.apply(fn, null, [1]); }",
            {"apply", "call", "Reflect.apply"},
        ),
        (
            "java",
            "java",
            "class App { void target(Object value) {} "
            "void caller(java.lang.reflect.Method method, Object object) throws Exception "
            "{ method.invoke(object); } }",
            {"invoke"},
        ),
    ],
)
def test_dispatch_primitives_are_evidence_candidates(
    tmp_path: Path, language: str, suffix: str, source: str, expected: set[str]
) -> None:
    (tmp_path / f"app.{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language=language)
    candidates = [
        row
        for row in engine.caller_inventory("target")["candidates"]
        if "dispatch_primitive" in row["reasons"]
    ]
    for name in expected:
        assert any(name in row["call_site"]["syntax"] for row in candidates)


def test_php_dispatch_table_and_variable_callees_are_visible(tmp_path: Path) -> None:
    (tmp_path / "app.php").write_text(
        "<?php function target($value) {} function caller($fn, $obj, $method) {"
        '$fn(1); $obj->$method(1); call_user_func("target", 1); '
        'call_user_func_array("target", [1]); forward_static_call("target", 1); '
        'forward_static_call_array("target", [1]); $obj->invoke(1); $obj->invokeArgs([1]); '
        "$obj->other(1); }"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="php")
    candidates = engine.caller_inventory("target")["candidates"]
    for name in (
        "call_user_func(",
        "call_user_func_array(",
        "forward_static_call(",
        "forward_static_call_array(",
        "invoke(",
        "invokeArgs(",
    ):
        assert any(
            name in row["call_site"]["syntax"] and "dispatch_primitive" in row["reasons"]
            for row in candidates
        )
    for syntax in ("$fn(1)", "$obj->$method(1)"):
        row = next(row for row in candidates if row["call_site"]["syntax"] == syntax)
        assert "dynamic_callee" in row["reasons"]
    assert all(row["call_site"]["syntax"] != "$obj->other(1)" for row in candidates)


@pytest.mark.parametrize("syntax", ["(fn)(value)", "items[key](value)"])
def test_expression_callees_remain_dynamic_candidates(tmp_path: Path, syntax: str) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    dynamic = next(site for site in graph.call_sites.values() if site.syntax == "fn(value)")
    graph.call_sites[dynamic.id] = replace(dynamic, syntax=syntax)
    candidates = engine.caller_inventory("target")["candidates"]
    assert any(
        row["call_site"]["syntax"] == syntax and "dynamic_callee" in row["reasons"]
        for row in candidates
    )


def test_php_visibility_records_declarations_and_not_promoted_properties(tmp_path: Path) -> None:
    (tmp_path / "app.php").write_text(
        "<?php class Box { function normal() {} private function hidden() {} "
        "protected function hook() {} public static function explicit() {} "
        "function __construct(private int $value) {} } "
        "interface Api { function required(); } trait Guard { protected function guarded() {} } "
        "function free($value) { $closure = function() {}; }"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="php")
    for name, visibility in {
        "Box.normal": "public",
        "Box.hidden": "private",
        "Box.hook": "protected",
        "Box.explicit": "public",
        "Box.__construct": "public",
        "Api.required": "public",
        "Guard.guarded": "protected",
    }.items():
        assert engine.caller_inventory(name)["visibility"] == visibility
    assert engine.caller_inventory("free")["visibility"] is None
    functions = [
        node for node in engine._store._graph.nodes.values() if node.kind.value == "function"
    ]
    assert all("php_visibility" not in dict(node.attributes) for node in functions)


def test_entrypoint_evidence_and_inventory_reads_do_not_supply_completeness(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    graph.entrypoints["app:target"] = EntrypointTag(EntrypointKind.API, description="Endpoint")
    fact = EntrypointEvidence(
        "app:target", "reference", "callback", SourceLocation(str(tmp_path / "app.py"), 1, 1)
    )
    unrelated = replace(fact, node_id="app:other")
    graph.entrypoint_evidence = {fact.id: fact, unrelated.id: unrelated}
    before = engine.to_snapshot()
    result = engine.caller_inventory("target")
    assert (
        result["entrypoint"]["kind"] == "api" and result["entrypoint"]["description"] == "Endpoint"
    )
    assert len(result["entrypoint_evidence"]) == 1
    assert result["entrypoint_evidence"][0]["rule"] == "callback"
    assert result["entrypoint_evidence"][0]["node_id"] == "app:target"
    assert engine.to_snapshot() == before
    assert "complete_callers" not in result
    assert "caller_completeness_unverified" in engine.constraint_summary("target", 0)["gaps"]
    assert QueryEngine.from_snapshot(before).caller_inventory("target") == result


def test_missing_nodes_and_frozen_inventory_models(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    assert engine.caller_inventory("missing") == {}
    assert engine._store.caller_inventory("missing") is None
    assert engine._store._graph.caller_inventory("missing") is None
    result = engine._store.caller_inventory("app:target")
    assert result is not None
    for value, field in (
        (result, "node_id"),
        (result.incoming[0], "edge"),
        (result.candidates[0], "reasons"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, None)
    for name in ("visibility", "entrypoint_evidence"):
        assert (
            inspect.signature(CallerInventory).parameters[name].kind
            == inspect.Parameter.KEYWORD_ONLY
        )


@pytest.mark.parametrize("uncertainty", ["missing", "origin", "kind", "inferred"])
def test_proxy_and_missing_targets_keep_candidate_evidence(
    tmp_path: Path, uncertainty: str
) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    site = next(site for site in graph.call_sites.values() if site.syntax == "fn(value)")
    graph.edges = [edge for edge in graph.edges if edge.location != site.location]
    target = graph.nodes["app:other"]
    if uncertainty == "missing":
        graph.nodes.pop(target.id)
    elif uncertainty == "origin":
        graph.nodes[target.id] = replace(target, origin=NodeOrigin.PROXY)
    elif uncertainty == "kind":
        graph.nodes[target.id] = replace(target, kind=NodeKind.PROXY)
    confidence = EdgeConfidence.INFERRED if uncertainty == "inferred" else EdgeConfidence.CERTAIN
    graph.edges.append(
        CodeEdge(site.caller_id, target.id, EdgeKind.CALLS, confidence, site.location)
    )
    inventory = graph.caller_inventory("app:target")
    assert inventory is not None
    assert any(row.call_site_id == site.id for row in inventory.candidates)


@pytest.mark.parametrize(
    ("syntax", "language", "execution", "reasons"),
    [
        ("TARGET(value)", "php", "call", ["name_match"]),
        ("TARGET(value)", "python", "call", []),
        (" target 7 9 ", "bash", "call", ["name_match"]),
        ("other(value)", "unknown", "unknown", ["dynamic_callee"]),
        ("items]", "unknown", "call", ["dynamic_callee"]),
        (" ", "unknown", "call", ["dynamic_callee"]),
    ],
)
def test_candidate_names_respect_language_and_unknown_execution(
    tmp_path: Path, syntax: str, language: str, execution: str, reasons: list[str]
) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    site = next(site for site in graph.call_sites.values() if site.syntax == "fn(value)")
    updated = replace(site, syntax=syntax, language=language, execution=execution)
    graph.call_sites.pop(site.id)
    graph.call_sites[updated.id] = updated
    rows = [
        row
        for row in engine.caller_inventory("target")["candidates"]
        if row["call_site_id"] == updated.id
    ]
    assert [row["reasons"] for row in rows] == ([reasons] if reasons else [])


@pytest.mark.parametrize("value", ["internal", 7, None])
def test_other_frontends_preserve_only_declared_string_visibility(
    tmp_path: Path, value: str | int | None
) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    graph.nodes["app:target"] = replace(
        graph.nodes["app:target"], attributes=(("visibility", value),)
    )
    assert engine.caller_inventory("target")["visibility"] == (
        value if isinstance(value, str) else None
    )


def test_php_candidate_matching_folds_both_declared_and_invoked_names(tmp_path: Path) -> None:
    (tmp_path / "app.php").write_text("<?php function Target($value) {} function caller($v) {}")
    engine = QueryEngine.from_directory(str(tmp_path), language="php")
    graph = engine._store._graph
    from trailmark.models import CallSite

    location = graph.nodes["app:caller"].location
    site = CallSite(
        "app:caller", "php", location, "0" * 64, "TARGET($v)", source_key=("root", "app.php")
    )
    graph.call_sites[site.id] = site
    assert engine.caller_inventory("Target")["candidates"][0]["reasons"] == ["name_match"]


def test_a_reference_at_a_dynamic_call_location_does_not_attest_an_incoming_call(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    site = next(site for site in graph.call_sites.values() if site.syntax == "fn(value)")
    graph.edges.append(
        CodeEdge(
            site.caller_id,
            "app:target",
            EdgeKind.REFERENCES,
            confidence=EdgeConfidence.CERTAIN,
            location=site.location,
        )
    )
    engine._store.rebuild_index()
    result = engine.caller_inventory("target")
    assert any(row["call_site_id"] == site.id for row in result["candidates"])
    assert not any(row["call_site_id"] == site.id for row in result["incoming"])
    assert any(
        row["location"]["start_line"] == site.location.start_line for row in result["references"]
    )
