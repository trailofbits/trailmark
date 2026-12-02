"""Per-site results expose accepted evidence, individual gaps and reviewable assumptions."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from trailmark.models import (
    ArgumentRef,
    ConstraintBoolean,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    ConstraintSummary,
    EntrypointKind,
    EntrypointTag,
    SiteContribution,
)
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_new_summary_fields_require_named_arguments() -> None:
    predicate = ConstraintBoolean("true")
    with pytest.raises(TypeError):
        SiteContribution(None, "app:caller", None, "unknown", predicate, ())  # ty: ignore[too-many-positional-arguments]
    with pytest.raises(TypeError):
        ConstraintSummary("app:target", 0, predicate, (), (), (), (), "unknown", ())  # ty: ignore[too-many-positional-arguments]


def _save(engine: QueryEngine, caller: str, value: str, *, reviewed: bool = True) -> None:
    node_id = engine._store.find_node_id(caller)
    assert node_id is not None
    site = engine._store.call_sites(node_id)[0]
    assert engine.annotate_constraint(
        caller,
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", value),)),
        semantics="reviewed:text",
        reviewed=reviewed,
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
    )


def _engine(tmp_path: Path) -> QueryEngine:
    (tmp_path / "app.py").write_text(
        "def target(value): return value\n"
        "def left(value): return target(value)\n"
        "def right(value): return target(value)\n"
    )
    return QueryEngine.from_directory(str(tmp_path))


def test_each_incoming_site_keeps_its_predicate_and_evidence(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _save(engine, "left", "alpha")
    _save(engine, "right", "beta")
    result = engine.constraint_summary("target", 0)
    assert result["status"] == "unknown"
    assert result["unblock"] == ("complete_callers",)
    assert result["gaps"] == ("caller_completeness_unverified",)
    sites = {site["caller_id"]: site for site in result["sites"]}
    for caller, value in (("app:left", "alpha"), ("app:right", "beta")):
        site = sites[caller]
        assert site["status"] == "conditional"
        assert site["predicate"]["subject"] == {"parameter": 0, "slices": ()}
        assert site["predicate"]["values"][0]["value"] == value
        assert site["claims"][0]["predicate"]["values"][0]["value"] == value
        assert site["call_site_id"] == engine._store.call_sites(caller)[0].id
        assert site["location"]["file_path"] == str(tmp_path / "app.py")
        assert site["gaps"] == site["unblock"] == site["forwarded"] == ()
    conditional = engine.constraint_summary("target", 0, assumptions=result["unblock"])
    assert conditional["status"] == "conditional"
    assert conditional["unblock"] == ()
    json.dumps(conditional)
    model = engine._store.constraint_summary("app:target", 0)
    assert model is not None and isinstance(model.sites[0], SiteContribution)
    with pytest.raises(FrozenInstanceError):
        model.sites[0].status = "unknown"  # ty: ignore[invalid-assignment]


def test_unconstrained_site_remains_visible_beside_a_constrained_site(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _save(engine, "left", "alpha")
    result = engine.constraint_summary("target", 0, assumptions=("complete_callers",))
    sites = {site["caller_id"]: site for site in result["sites"]}
    assert sites["app:left"]["status"] == "conditional"
    assert sites["app:right"]["status"] == "unknown"
    assert sites["app:right"]["gaps"] == ("unconstrained_incoming_argument",)
    assert sites["app:right"]["claims"] == ()
    assert result["gaps"] == ("unconstrained_incoming_argument",)
    assert result["status"] == "unknown"


@pytest.mark.parametrize(
    ("language", "source", "reviewed", "expected"),
    [
        (
            "python",
            "def target(value): return value\ndef caller(value): return target(value)\n",
            False,
            {"accept_asserted_constraints"},
        ),
        (
            "c",
            "int target(int value) { return value; }\n"
            "int caller(int value) { return target(value); }\n",
            False,
            {"accept_asserted_constraints", "argument_mapping", "identity_parameter_value"},
        ),
        (
            "php",
            "<?php function target(string $value) { return $value; } "
            "function caller($value) { return target($value); }",
            True,
            {"argument_mapping", "identity_parameter_value"},
        ),
    ],
)
def test_returned_unblock_assumptions_cover_mapping_value_and_acceptance_gaps(
    tmp_path: Path, language: str, source: str, reviewed: bool, expected: set[str]
) -> None:
    suffix = {"python": "py", "c": "c", "php": "php"}[language]
    (tmp_path / f"app.{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language=language)
    _save(engine, "caller", "alpha", reviewed=reviewed)
    initial = engine.constraint_summary("target", 0)
    assert initial["status"] == "unknown"
    proposed = {name.partition(":")[0] for name in initial["sites"][0]["unblock"]}
    assert proposed == expected
    assert set(initial["unblock"]) == {"complete_callers", *initial["sites"][0]["unblock"]}
    accepted = engine.constraint_summary("target", 0, assumptions=initial["unblock"])
    assert accepted["status"] == "conditional"
    assert accepted["gaps"] == accepted["unblock"] == ()
    assert accepted["sites"][0]["predicate"]["values"][0]["value"] == "alpha"
    assert len(accepted["sites"][0]["claims"]) == 1


def test_entrypoint_unblock_is_an_explicit_narrowing_assumption(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _save(engine, "left", "alpha")
    _save(engine, "right", "beta")
    graph = engine._store._graph
    target = graph.nodes["app:target"]
    graph.entrypoints[target.id] = EntrypointTag(EntrypointKind.API)
    engine.add_entrypoint_evidence(
        EntrypointEvidence(target.id, "heuristic", "review", target.location)
    )
    initial = engine.constraint_summary("target", 0)
    assert initial["unblock"] == ("complete_callers", "exclude_external_entrypoint:app:target")
    assert {"known_external_entrypoint", "entrypoint_evidence_unreviewed"} <= set(initial["gaps"])
    accepted = engine.constraint_summary("target", 0, assumptions=initial["unblock"])
    assert accepted["status"] == "conditional"
    assert accepted["assumptions"] == initial["unblock"]


def test_missing_site_reports_the_incoming_caller_and_edge_location(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    missing = engine._store.call_sites("app:left")[0]
    engine._store._graph.call_sites.pop(missing.id)
    result = engine.constraint_summary("target", 0)
    site = next(site for site in result["sites"] if site["caller_id"] == "app:left")
    assert site["call_site_id"] is None
    assert site["location"]["start_line"] == missing.location.start_line
    assert site["gaps"] == ("incoming_call_evidence_incomplete",)
    assert site["claims"] == site["unblock"] == ()
    assert result["status"] == "unknown"


@pytest.mark.parametrize("call", ["target()", "target(*values)"])
def test_missing_and_unpacked_operands_do_not_get_false_mapping_proposals(
    tmp_path: Path, call: str
) -> None:
    (tmp_path / "app.py").write_text(
        f"def target(value): return value\ndef caller(values): return {call}\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path))
    result = engine.constraint_summary("target", 0)
    assert result["sites"][0]["gaps"] == ("parameter_binding_unknown",)
    assert result["sites"][0]["unblock"] == ()
    assert result["unblock"] == ("complete_callers",)
    assert result["status"] == "unknown"
