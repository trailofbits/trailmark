"""Validate typed policies and compare them with conditional incoming evidence."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from trailmark.analysis.constraint_entailment import entails
from trailmark.analysis.constraint_freshness import signature_digest
from trailmark.analysis.constraints import summarize
from trailmark.models.constraints import (
    ConstraintEntailment,
    ConstraintExpr,
    ConstraintRequirement,
    ConstraintSummary,
    PreconditionCheck,
    SiteEntailment,
    validate_parameter_predicate,
)

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph


def validate_options(assumptions: tuple[str, ...], max_depth: int) -> None:
    """Check query options even when no typed policy was attached."""
    if type(max_depth) is not int or not 0 <= max_depth <= 32:
        raise ValueError("Constraint max_depth must be an integer from 0 through 32")
    if (
        not isinstance(assumptions, tuple)
        or any(not isinstance(value, str) or not value.strip() for value in assumptions)
        or len(set(assumptions)) != len(assumptions)
    ):
        raise ValueError("Summary assumptions must be distinct nonempty names")


def validate_requirement(
    graph: CodeGraph,
    node_id: str,
    requirement: ConstraintRequirement,
    *,
    require_current: bool,
    signature: str | None = None,
) -> None:
    current = signature_digest(graph, node_id) if signature is None else signature
    unchanged = current == requirement.signature_sha256
    if require_current and not unchanged:
        raise ValueError("Precondition has a stale declaration signature")
    if unchanged and requirement.parameter >= len(graph.nodes[node_id].parameters):
        raise ValueError("Unknown precondition parameter index")


def compare_summary(summary: ConstraintSummary, predicate: ConstraintExpr) -> ConstraintEntailment:
    """Keep independent results for every observed incoming route."""
    validate_parameter_predicate(predicate, summary.parameter)
    return ConstraintEntailment(
        entails(summary.predicate, predicate),
        summary,
        tuple(SiteEntailment(site, entails(site.predicate, predicate)) for site in summary.sites),
    )


def _unmet_requirement(summary: ConstraintSummary, gap: str) -> ConstraintEntailment:
    return ConstraintEntailment(
        "unknown",
        replace(summary, gaps=tuple(sorted({*summary.gaps, gap}))),
        tuple(SiteEntailment(site, "unknown") for site in summary.sites),
    )


def _check_current(
    graph: CodeGraph,
    node_id: str,
    requirement: ConstraintRequirement,
    assumptions: tuple[str, ...],
) -> ConstraintEntailment:
    summary = summarize(graph, node_id, requirement.parameter, assumptions)
    if not set(requirement.assumptions) <= set(assumptions):
        return _unmet_requirement(summary, "precondition_assumptions_unsatisfied")
    if set(summary.semantics) - {requirement.semantics}:
        return _unmet_requirement(summary, "precondition_semantics_mismatch")
    return compare_summary(summary, requirement.predicate)


def check_preconditions(
    graph: CodeGraph,
    node_id: str,
    *,
    assumptions: tuple[str, ...] = (),
    max_depth: int = 8,
) -> list[PreconditionCheck]:
    """Retain signature changes as stale policies instead of silently reattaching them."""
    validate_options(assumptions, max_depth)
    annotations = [
        (annotation, requirement)
        for annotation in graph.annotations.get(node_id, ())
        if (requirement := annotation.requirement) is not None
    ]
    if not annotations:
        return []
    current = signature_digest(graph, node_id)
    results = []
    for annotation, requirement in annotations:
        if current != requirement.signature_sha256:
            result = PreconditionCheck(
                annotation.description,
                annotation.source,
                requirement,
                "stale",
                None,
                gaps=("signature_changed",),
            )
        else:
            entailment = _check_current(graph, node_id, requirement, assumptions)
            result = PreconditionCheck(
                annotation.description,
                annotation.source,
                requirement,
                entailment.result,
                entailment,
                gaps=entailment.summary.gaps,
            )
        results.append(result)
    return results
