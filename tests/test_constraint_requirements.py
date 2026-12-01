"""Typed policies retain their signature and never accept their own assumptions."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any

import pytest

from trailmark.analysis.constraint_freshness import signature_digest
from trailmark.models import (
    Annotation,
    AnnotationKind,
    ArgumentRef,
    CodeGraph,
    ConstraintBoolean,
    ConstraintEntailment,
    ConstraintEvidence,
    ConstraintExpr,
    ConstraintLiteral,
    ConstraintPredicate,
    ConstraintRequirement,
    ConstraintSlice,
    ParameterRef,
    PreconditionCheck,
    SiteEntailment,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _equals(value: str, *, parameter: int = 0) -> ConstraintPredicate:
    return ConstraintPredicate(
        ParameterRef(parameter), "equals", (ConstraintLiteral("text", value),)
    )


def _engine(tmp_path: Path) -> QueryEngine:
    (tmp_path / "app.py").write_text(
        "def target(value): return value\n"
        "def left(value): return target(value)\n"
        "def right(value): return target(value)\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path))
    for caller, value in (("left", "alpha"), ("right", "beta")):
        _save(engine, caller, _equals(value))
    return engine


def _save(engine: QueryEngine, caller: str, predicate: ConstraintExpr) -> None:
    node_id = engine._store.find_node_id(caller)
    assert node_id is not None
    site = engine._store.call_sites(node_id)[0]
    assert isinstance(predicate, ConstraintPredicate)
    engine.annotate_constraint(
        caller,
        site.id,
        replace(predicate, subject=ArgumentRef(0, slices=predicate.subject.slices)),
        semantics="reviewed:text",
        reviewed=True,
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
    )


def test_entailment_reports_global_and_independent_site_results(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    query = _equals("alpha")
    result = engine.constraint_entails("target", 0, query, assumptions=("complete_callers",))
    assert result["result"] == "unknown"
    assert result["summary_status"] == "conditional" and result["gaps"] == ()
    sites = {site["caller_id"]: site for site in result["sites"]}
    assert {caller: site["result"] for caller, site in sites.items()} == {
        "app:left": "yes",
        "app:right": "no",
    }
    assert sites["app:left"]["claims"][0]["semantics"] == "reviewed:text"
    assert sites["app:right"]["location"]["start_line"] == 3
    assert sites["app:left"]["predicate"]["values"][0]["value"] == "alpha"
    assert sites["app:right"]["unblock"] == ()
    broader = replace(
        query, operation="one_of", values=(*query.values, ConstraintLiteral("text", "beta"))
    )
    assert engine.constraint_entails("target", 0, broader)["result"] == "unknown"
    proven = engine.constraint_entails("target", 0, broader, assumptions=("complete_callers",))
    assert proven["result"] == "yes"
    assert {site["result"] for site in proven["sites"]} == {"yes"}
    json.dumps(result)
    model = engine._store.constraint_entails("app:target", 0, query)
    assert isinstance(model, ConstraintEntailment)
    assert isinstance(model.sites[0], SiteEntailment)
    for value, field in ((model, "result"), (model.sites[0], "result")):
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, "no")


def test_preconditions_keep_prose_compatible_and_do_not_accept_saved_assumptions(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    engine.annotate("target", AnnotationKind.PRECONDITION, "Human policy", "manual")
    assert engine.check_preconditions("target") == []
    assert engine.annotations_of("target") == [
        {"kind": "precondition", "description": "Human policy", "source": "manual"}
    ]
    assert engine.annotate_precondition(
        "target",
        0,
        _equals("gamma"),
        semantics="reviewed:text",
        assumptions=("complete_callers",),
        source="llm",
        description="Only gamma",
    )
    unaccepted = engine.check_preconditions("target")[0]
    assert unaccepted["status"] == "unknown"
    assert "precondition_assumptions_unsatisfied" in unaccepted["gaps"]
    assert {site["result"] for site in unaccepted["sites"]} == {"unknown"}
    assert unaccepted["requirement"]["assumptions"] == ("complete_callers",)
    accepted = engine.check_preconditions("target", assumptions=("complete_callers",))[0]
    assert accepted["status"] == "no" and accepted["summary_status"] == "conditional"
    assert accepted["gaps"] == () and {site["result"] for site in accepted["sites"]} == {"no"}
    assert (accepted["description"], accepted["source"]) == ("Only gamma", "llm")
    assert engine.annotations_of("target")[1]["requirement"] == accepted["requirement"]
    json.dumps(accepted)
    model = engine._store.check_preconditions("app:target")[0]
    assert isinstance(model, PreconditionCheck)
    with pytest.raises(FrozenInstanceError):
        model.status = "yes"  # ty: ignore[invalid-assignment]
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.check_preconditions("target", assumptions=("complete_callers",)) == [accepted]


def test_mismatched_semantics_never_prove_a_policy(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine.annotate_precondition("target", 0, _equals("gamma"), semantics="another:text")
    result = engine.check_preconditions("target", assumptions=("complete_callers",))[0]
    assert result["status"] == "unknown"
    assert result["gaps"] == ("precondition_semantics_mismatch",)
    assert {site["result"] for site in result["sites"]} == {"unknown"}


@pytest.mark.parametrize("remove_parameter", [False, True])
def test_signature_change_is_stale_and_survives_snapshot(
    tmp_path: Path, remove_parameter: bool
) -> None:
    engine = _engine(tmp_path)
    engine.annotate_precondition("target", 0, _equals("alpha"), semantics="reviewed:text")
    graph = engine._store._graph
    unit = graph.nodes["app:target"]
    old_signature = signature_digest(graph, unit.id)
    graph.nodes[unit.id] = replace(unit, cyclomatic_complexity=42)
    assert signature_digest(graph, unit.id) == old_signature
    graph.nodes[unit.id] = replace(
        unit, parameters=() if remove_parameter else (replace(unit.parameters[0], name="changed"),)
    )
    graph.parameter_bindings.pop(unit.id)
    assert signature_digest(graph, unit.id) != old_signature
    result = engine.check_preconditions("target")[0]
    assert result["status"] == "stale"
    assert result["gaps"] == ("signature_changed",)
    assert result["summary_status"] == "unknown" and result["sites"] == []
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.check_preconditions("target") == [result]
    annotation = graph.annotations[unit.id][0]
    with pytest.raises(ValueError, match="stale declaration signature"):
        graph.add_annotation(unit.id, annotation)
    with pytest.raises(ValueError, match="stale declaration signature"):
        engine._store.add_annotation(unit.id, annotation)


@pytest.mark.parametrize("parameter", [-1, 1, True])
def test_new_policies_reject_unknown_parameter_indices(tmp_path: Path, parameter: Any) -> None:
    engine = _engine(tmp_path)
    predicate = ConstraintBoolean("true")
    with pytest.raises(ValueError, match="parameter index"):
        engine.annotate_precondition("target", parameter, predicate, semantics="text")


@pytest.mark.parametrize(
    "predicate",
    [
        _equals("alpha", parameter=1),
        replace(_equals("alpha"), subject=ArgumentRef(0)),
        "untyped",
    ],
)
def test_policies_reject_foreign_or_untyped_operands(tmp_path: Path, predicate: Any) -> None:
    engine = _engine(tmp_path)
    with pytest.raises(ValueError, match="selected callee parameter"):
        engine.annotate_precondition("target", 0, predicate, semantics="text")
    with pytest.raises(ValueError, match="selected callee parameter"):
        engine.constraint_entails("target", 0, predicate)


@pytest.mark.parametrize(
    "changes",
    [
        {"semantics": ""},
        {"semantics": " "},
        {"signature_sha256": "a" * 63},
        {"signature_sha256": "A" * 64},
        {"grammar_version": 2},
        {"grammar_version": True},
        {"assumptions": ["complete_callers"]},
        {"assumptions": ("x", "x")},
        {"assumptions": (" ",)},
    ],
)
def test_typed_requirement_rejects_invalid_payloads(changes: dict[str, Any]) -> None:
    valid = ConstraintRequirement(0, _equals("alpha"), "a" * 64, "text")
    assert valid.grammar_version == 1 and valid.assumptions == ()
    with pytest.raises(ValueError):
        replace(valid, **changes)


def test_requirement_nesting_is_bounded_and_models_are_immutable() -> None:
    predicate: ConstraintExpr = _equals("alpha")
    for _ in range(128):
        predicate = ConstraintBoolean("not", (predicate,))
    requirement = ConstraintRequirement(0, predicate, "a" * 64, "text")
    with pytest.raises(FrozenInstanceError):
        requirement.semantics = "other"  # ty: ignore[invalid-assignment]
    with pytest.raises(ValueError, match="nesting exceeds 128"):
        replace(requirement, predicate=ConstraintBoolean("not", (predicate,)))
    with pytest.raises(TypeError):
        ConstraintRequirement(0, _equals("alpha"), "a" * 64, "text", ())  # ty: ignore[too-many-positional-arguments]
    with pytest.raises(TypeError):
        ConstraintRequirement(0, _equals("alpha"), "a" * 64, "text", 1)  # ty: ignore[too-many-positional-arguments]
    with pytest.raises(TypeError):
        PreconditionCheck(
            "Policy",
            "manual",
            requirement,
            "unknown",
            None,
            (),  # ty: ignore[too-many-positional-arguments]
        )


def test_annotation_requires_a_typed_precondition_payload() -> None:
    requirement = ConstraintRequirement(0, _equals("alpha"), "a" * 64, "text")
    annotation = Annotation(
        AnnotationKind.PRECONDITION, "Policy", "manual", requirement=requirement
    )
    assert annotation.constraint is None and annotation.requirement == requirement
    with pytest.raises(ValueError, match="only on preconditions"):
        Annotation(AnnotationKind.ASSUMPTION, "Policy", "manual", requirement=requirement)
    with pytest.raises(ValueError, match="must be a ConstraintRequirement"):
        Annotation(AnnotationKind.PRECONDITION, "Policy", "manual", requirement="text")  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        Annotation(AnnotationKind.PRECONDITION, "Policy", "manual", None, requirement)  # ty: ignore[too-many-positional-arguments]


@pytest.mark.parametrize(
    "options",
    [
        {"max_depth": -1},
        {"max_depth": 33},
        {"max_depth": True},
        {"max_depth": 1.5},
        {"assumptions": ["x"]},
        {"assumptions": ("x", "x")},
        {"assumptions": ("",)},
    ],
)
def test_query_options_are_validated_without_a_saved_policy(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    engine = _engine(tmp_path)
    with pytest.raises(ValueError):
        engine.check_preconditions("target", **options)
    with pytest.raises(ValueError):
        engine.constraint_entails("target", 0, _equals("alpha"), **options)


@pytest.mark.parametrize("depth", [0, 8, 32])
def test_supported_depths_and_missing_nodes(tmp_path: Path, depth: int) -> None:
    engine = _engine(tmp_path)
    assert engine.check_preconditions("target", max_depth=depth) == []
    assert (
        engine.constraint_entails("target", 0, _equals("alpha"), max_depth=depth)["result"]
        == "unknown"
    )
    assert engine.constraint_entails("missing", 0, _equals("alpha")) == {}
    assert engine.check_preconditions("missing") == []
    assert engine.annotate_precondition("missing", 0, _equals("alpha"), semantics="text") is False
    assert engine._store.constraint_entails("missing", 0, _equals("alpha")) is None
    assert engine._store.check_preconditions("missing") == []
    with pytest.raises(ValueError, match="Unknown"):
        engine._store.signature_digest("missing")


def test_inconsistent_length_claims_remain_unknown_evidence(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    for length in (35, 36):
        _save(
            engine,
            "left",
            ConstraintPredicate(
                ParameterRef(0),
                "length",
                (ConstraintLiteral("integer", length),),
                unit="codepoints",
            ),
        )
    result = engine.constraint_entails(
        "target", 0, _equals("alpha"), assumptions=("complete_callers",)
    )
    assert result["result"] == "unknown"
    assert "unsatisfiable_incoming_constraint" in result["gaps"]
    assert (
        next(site for site in result["sites"] if site["caller_id"] == "app:left")["result"]
        == "unknown"
    )


def _php_engine(tmp_path: Path) -> QueryEngine:
    (tmp_path / "app.php").write_text(
        "<?php function bar(string $string, array $optional = []): string { return $string; }\n"
        "function baz(string $string, array $optional = []): string { return $string; }\n"
        "function foo(string $string, array $optional = []): string {\n"
        'if (strlen($string) === 35 && substr($string, 0, 3) === "v1:" '
        "&& ctype_xdigit(substr($string, 3))) {\n"
        "return bar($string, $optional); } return baz($string, $optional); }\n"
    )
    return QueryEngine.from_directory(str(tmp_path), language="php")


def _php_facts() -> ConstraintBoolean:
    return ConstraintBoolean(
        "and",
        (
            ConstraintPredicate(
                ArgumentRef(0), "length", (ConstraintLiteral("integer", 35),), unit="bytes"
            ),
            ConstraintPredicate(
                ArgumentRef(0), "prefix", (ConstraintLiteral("bytes", b"v1:".hex()),), unit="bytes"
            ),
            ConstraintPredicate(
                ArgumentRef(0, slices=(ConstraintSlice(3, None, "bytes"),)),
                "charset",
                (ConstraintLiteral("bytes", b"0123456789abcdefABCDEF".hex()),),
                unit="bytes",
            ),
        ),
    )


def test_php_issue_212_crlf_query_is_explicit_and_conditional(tmp_path: Path) -> None:
    engine = _php_engine(tmp_path)
    site = next(
        site
        for site in engine._store.call_sites("app:foo")
        if site.syntax == "bar($string, $optional)"
    )
    engine.annotate_constraint(
        "foo",
        site.id,
        _php_facts(),
        semantics="php-8:bytes",
        reviewed=True,
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
    )
    query = ConstraintBoolean(
        "not",
        (
            ConstraintPredicate(
                ParameterRef(0),
                "contains",
                (ConstraintLiteral("bytes", b"\r\n".hex()),),
                unit="bytes",
            ),
        ),
    )
    assert engine.constraint_entails("bar", 0, query)["result"] == "unknown"
    assumptions = ("complete_callers", f"argument_mapping:{site.id}:0=0")
    result = engine.constraint_entails("bar", 0, query, assumptions=assumptions)
    assert result["result"] == "yes" and result["summary_status"] == "conditional"
    assert result["gaps"] == () and result["sites"][0]["result"] == "yes"
    assert (
        engine.constraint_entails(
            "bar", 1, replace(_equals("x"), subject=ParameterRef(1)), assumptions=assumptions
        )["result"]
        == "unknown"
    )


def test_snapshot_rejects_current_policy_with_missing_parameter(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine.annotate_precondition("target", 0, _equals("alpha"), semantics="text")
    graph = engine._store._graph
    requirement = graph.annotations["app:target"][0].requirement
    assert requirement is not None
    graph.annotations["app:target"][0] = Annotation(
        AnnotationKind.PRECONDITION,
        "Bad",
        "manual",
        requirement=replace(requirement, parameter=1, predicate=_equals("alpha", parameter=1)),
    )
    with pytest.raises(ValueError, match="parameter index"):
        CodeGraph.from_snapshot(graph.to_snapshot())
