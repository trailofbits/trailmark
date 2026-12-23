"""Validate, retain, and conditionally summarize claims without inferring source semantics."""

from __future__ import annotations

from typing import TYPE_CHECKING

from trailmark.analysis._constraint_forwarding import summarize_forwarded
from trailmark.analysis.constraint_freshness import stale_reasons
from trailmark.models.constraints import (
    ArgumentRef,
    CallSite,
    ClaimDependencies,
    ConstraintBoolean,
    ConstraintClaim,
    ConstraintExpr,
    ConstraintSummary,
    ParameterForward,
    ParameterRef,
    validate_summary_options,
)

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph


def validate_claim(
    graph: CodeGraph,
    caller_id: str,
    claim: ConstraintClaim,
    *,
    require_current: bool,
    dependencies: ClaimDependencies | None = None,
) -> None:
    site = graph.call_sites.get(claim.call_site_id)
    _validate_claim_owner(graph, caller_id, site)
    reasons = stale_reasons(graph, claim, current=dependencies)
    if site is not None and site.execution != "call" and not reasons:
        raise ValueError("Deferred or unknown execution cannot carry an invocation constraint")
    if require_current:
        if site is None:
            raise ValueError("Constraint call site does not belong to its annotation owner")
        if reasons:
            raise ValueError(
                f"Constraint claim has stale dependencies or evidence digest: {', '.join(reasons)}"
            )
    _validate_operands(
        None if reasons else site,
        claim.predicate,
        caller_parameters=None if reasons else len(graph.nodes[caller_id].parameters),
    )


def _validate_claim_owner(graph: CodeGraph, caller_id: str, site: CallSite | None) -> None:
    if caller_id not in graph.nodes or site is not None and site.caller_id != caller_id:
        raise ValueError("Constraint call site does not belong to its annotation owner")


def _validate_subject(subject: ArgumentRef | ParameterRef, site: CallSite | None) -> None:
    if not isinstance(subject, ArgumentRef):
        raise ValueError("Constraint subject is not an observed operand at this call site")
    if site is None:
        return
    if subject.receiver:
        if site.receiver is None:
            raise ValueError("Constraint subject is not an observed operand at this call site")
        return
    if subject.index is None or subject.index >= len(site.arguments):
        raise ValueError("Constraint subject is not an observed operand at this call site")


def _validate_operands(
    site: CallSite | None, predicate: ConstraintExpr, *, caller_parameters: int | None = None
) -> None:
    pending = [(predicate, 0)]
    while pending:
        expression, depth = pending.pop()
        if depth > 128:
            raise ValueError("Constraint expression nesting exceeds 128")
        if isinstance(expression, ConstraintBoolean):
            pending.extend((term, depth + 1) for term in expression.terms)
            continue
        if isinstance(expression, ParameterForward):
            _validate_subject(expression.argument, site)
            if caller_parameters is not None and expression.parameter >= caller_parameters:
                raise ValueError("Unknown forwarding caller parameter index")
        else:
            _validate_subject(expression.subject, site)


def _validate_summary_inputs(
    graph: CodeGraph,
    node_id: str,
    parameter: int,
    assumptions: tuple[str, ...],
    *,
    max_depth: int = 8,
) -> None:
    if type(parameter) is not int or not 0 <= parameter < len(graph.nodes[node_id].parameters):
        raise ValueError("Unknown callee parameter index")
    validate_summary_options(assumptions, max_depth)


def summarize(
    graph: CodeGraph,
    node_id: str,
    parameter: int,
    assumptions: tuple[str, ...],
    *,
    max_depth: int = 8,
) -> ConstraintSummary:
    """Summarize direct claims and explicitly attested forwarding with bounded traversal."""
    _validate_summary_inputs(graph, node_id, parameter, assumptions, max_depth=max_depth)
    return summarize_forwarded(graph, node_id, parameter, assumptions, max_depth=max_depth)
