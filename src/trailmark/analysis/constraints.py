"""Validate, retain, and conditionally summarize claims without inferring source semantics."""

from __future__ import annotations

from dataclasses import replace
from itertools import groupby
from typing import TYPE_CHECKING

from trailmark.analysis.constraint_entailment import satisfiable
from trailmark.analysis.constraint_freshness import claim_dependencies, stale_reasons
from trailmark.models.constraints import (
    ArgumentRef,
    CallSite,
    ClaimDependencies,
    ConstraintBoolean,
    ConstraintClaim,
    ConstraintExpr,
    ConstraintPredicate,
    ConstraintSummary,
    ParameterBinding,
    ParameterForward,
    ParameterRef,
    SiteContribution,
    validate_summary_options,
)
from trailmark.models.nodes import CodeUnit, SourceLocation

if TYPE_CHECKING:
    from collections.abc import Sequence

    from trailmark.models.edges import CodeEdge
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


def _combine(operation: str, terms: list[ConstraintExpr]) -> ConstraintExpr:
    if operation == "and":
        if any(term == ConstraintBoolean("false") for term in terms):
            return ConstraintBoolean("false")
        terms = [term for term in terms if term != ConstraintBoolean("true")]
    else:
        if any(term == ConstraintBoolean("true") for term in terms):
            return ConstraintBoolean("true")
        terms = [term for term in terms if term != ConstraintBoolean("false")]
    terms = list(dict.fromkeys(terms))
    if not terms:
        return ConstraintBoolean("true" if operation == "and" else "false")
    if len(terms) == 1:
        return terms[0]
    return ConstraintBoolean("and" if operation == "and" else "or", tuple(terms))


def _project_predicate(
    expression: ConstraintPredicate, argument: int, parameter: int
) -> tuple[ConstraintExpr, bool]:
    subject = expression.subject
    if isinstance(subject, ArgumentRef) and not subject.receiver and subject.index == argument:
        return replace(expression, subject=ParameterRef(parameter, subject.slices)), True
    return ConstraintBoolean("true"), False


def _project_forward(
    expression: ParameterForward,
    argument: int,
    forwarded: dict[ParameterForward, ConstraintExpr],
) -> ConstraintExpr:
    if expression.argument.index == argument and expression in forwarded:
        return forwarded[expression]
    return ConstraintBoolean("true")


def _project(
    expression: ConstraintExpr,
    argument: int,
    parameter: int,
    *,
    forwarded: dict[ParameterForward, ConstraintExpr] | None = None,
) -> tuple[ConstraintExpr, bool]:
    if isinstance(expression, ConstraintPredicate):
        return _project_predicate(expression, argument, parameter)
    if isinstance(expression, ParameterForward):
        return _project_forward(expression, argument, forwarded or {}), False
    if expression.operation in {"true", "false"}:
        return expression, True
    terms = [_project(term, argument, parameter, forwarded=forwarded) for term in expression.terms]
    precise = all(known for _, known in terms)
    if expression.operation == "not":
        return (_negate(terms[0][0]), True) if precise else (ConstraintBoolean("true"), False)
    return _combine(expression.operation, [term for term, _ in terms]), precise


def _negate(expression: ConstraintExpr) -> ConstraintExpr:
    if expression == ConstraintBoolean("true"):
        return ConstraintBoolean("false")
    if expression == ConstraintBoolean("false"):
        return ConstraintBoolean("true")
    return ConstraintBoolean("not", (expression,))


def _explicit_mapping(site: CallSite, mappings: list[str]) -> int | None:
    if len(mappings) != 1:
        return None
    try:
        index = int(mappings[0])
    except ValueError:
        return None
    valid = (
        str(index) == mappings[0]
        and 0 <= index < len(site.arguments)
        and site.arguments[index].kind not in {"unpacked", "implicit"}
    )
    return index if valid else None


def _inferred_argument(
    profile: tuple[ParameterBinding, ...], site: CallSite, parameter: int
) -> int | None:
    slot = profile[parameter]
    named = [
        argument.index
        for argument in site.arguments
        if argument.name == slot.name and slot.kind != "positional_only"
    ]
    positional_slots = [
        index
        for index, binding in enumerate(profile)
        if binding.kind in {"positional_only", "positional_or_keyword"}
    ]
    positional_arguments = [
        argument.index for argument in site.arguments if argument.kind == "positional"
    ]
    ordinal = positional_slots.index(parameter) if parameter in positional_slots else None
    positional = (
        positional_arguments[ordinal]
        if ordinal is not None and ordinal < len(positional_arguments)
        else None
    )
    return named[0] if named else positional


def _named_slots(
    profile: tuple[ParameterBinding, ...], site: CallSite, supplied: set[int]
) -> set[int] | None:
    names = [argument.name for argument in site.arguments if argument.kind == "named"]
    slots = {
        slot.name: index
        for index, slot in enumerate(profile)
        if slot.kind in {"positional_or_keyword", "keyword_only"}
    }
    if len(names) != len(set(names)):
        return None
    if set(names) - slots.keys() and not any(slot.kind == "var_keyword" for slot in profile):
        return None
    mapped = {slots[name] for name in names if name in slots}
    if mapped & supplied:
        return None
    return supplied | mapped


def _check_arity(unit: CodeUnit, profile: tuple[ParameterBinding, ...], site: CallSite) -> None:
    order = tuple(kind for kind, _ in groupby(argument.kind for argument in site.arguments))
    if order not in {(), ("positional",), ("named",), ("positional", "named")}:
        raise ValueError("Unsupported source argument order")
    positional = [
        index
        for index, slot in enumerate(profile)
        if slot.kind in {"positional_only", "positional_or_keyword"}
    ]
    actual = [argument.index for argument in site.arguments if argument.kind == "positional"]
    if len(actual) > len(positional) and not any(slot.kind == "var_positional" for slot in profile):
        raise ValueError("Too many positional arguments")
    supplied = _named_slots(profile, site, set(positional[: len(actual)]))
    if supplied is None:
        raise ValueError("Unsupported named argument mapping")
    if not all(
        index in supplied
        or parameter.default is not None
        or profile[index].kind in {"var_positional", "var_keyword"}
        for index, parameter in enumerate(unit.parameters)
    ):
        raise ValueError("Missing required argument")


def _bound_argument(
    graph: CodeGraph, node_id: str, site: CallSite, parameter: int, assumptions: tuple[str, ...]
) -> int | None:
    profile = graph.parameter_bindings.get(node_id)
    if profile is not None and (
        tuple(slot.name for slot in profile)
        != tuple(slot.name for slot in graph.nodes[node_id].parameters)
        or profile[parameter].kind in {"var_positional", "var_keyword"}
    ):
        return None
    prefix = f"argument_mapping:{site.id}:{parameter}="
    mappings = [value[len(prefix) :] for value in assumptions if value.startswith(prefix)]
    if mappings:
        return _explicit_mapping(site, mappings)
    if profile is None:
        return None
    try:
        _check_arity(graph.nodes[node_id], profile, site)
    except ValueError:
        return None
    slot = profile[parameter]
    if (
        not slot.value_preserving
        and f"identity_parameter_value:{site.id}:{parameter}" not in assumptions
    ):
        return None
    if slot.kind in {"unknown", "var_positional", "var_keyword"}:
        return None
    return _inferred_argument(profile, site, parameter)


_UNBLOCK = {
    "asserted_constraint_not_accepted": "accept_asserted_constraints",
    "caller_completeness_unverified": "complete_callers",
    "known_external_entrypoint": "exclude_external_entrypoint:{node_id}",
    "entrypoint_evidence_unreviewed": "exclude_external_entrypoint:{node_id}",
}


def _unblock(
    gaps: set[str],
    node_id: str,
    *,
    site: CallSite | None = None,
    parameter: int = 0,
) -> tuple[str, ...]:
    values = {_UNBLOCK[gap].format(node_id=node_id) for gap in gaps & _UNBLOCK.keys()}
    if site is not None:
        values.update(_binding_unblock(gaps, site, parameter))
    return tuple(sorted(values))


def _binding_unblock(gaps: set[str], site: CallSite, parameter: int) -> set[str]:
    values = set()
    if (
        "parameter_binding_unknown" in gaps
        and parameter < len(site.arguments)
        and site.arguments[parameter].kind not in {"unpacked", "implicit"}
    ):
        values.add(f"argument_mapping:{site.id}:{parameter}={parameter}")
    if "parameter_value_conversion_unknown" in gaps:
        values.add(f"identity_parameter_value:{site.id}:{parameter}")
    return values


def _contribution(
    site: CallSite | None,
    occurrence: tuple[str, SourceLocation | None],
    node_id: str,
    parameter: int,
    predicate: ConstraintExpr,
    *,
    gaps: set[str],
    claims: list[ConstraintClaim],
) -> SiteContribution:
    return SiteContribution(
        site.id if site is not None else None,
        occurrence[0],
        occurrence[1],
        "unknown" if predicate == ConstraintBoolean("true") else "conditional",
        predicate,
        gaps=tuple(sorted(gaps)),
        unblock=_unblock(gaps, node_id, site=site, parameter=parameter),
        claims=tuple(claims),
    )


def _accepted_claims(
    graph: CodeGraph,
    site: CallSite,
    assumptions: tuple[str, ...],
    *,
    edges: Sequence[CodeEdge] | None = None,
) -> tuple[list[ConstraintClaim], set[str]]:
    claims = []
    gaps = set()
    current = None
    for annotation in graph.annotations.get(site.caller_id, []):
        claim = annotation.constraint
        if claim is None or claim.call_site_id != site.id:
            continue
        if current is None:
            current = claim_dependencies(graph, site, edges=edges)
        if stale_reasons(graph, claim, current=current):
            gaps.add("stale_constraint")
        elif not set(claim.assumptions) <= set(assumptions):
            gaps.add("constraint_assumptions_unsatisfied")
        elif claim.justification == "asserted" and "accept_asserted_constraints" not in assumptions:
            gaps.add("asserted_constraint_not_accepted")
        else:
            claims.append(claim)
    return claims, gaps


def _binding_gaps(graph: CodeGraph, node_id: str, parameter: int) -> tuple[str, ...]:
    profile = graph.parameter_bindings.get(node_id, ())
    if parameter < len(profile) and not profile[parameter].value_preserving:
        return "parameter_binding_unknown", "parameter_value_conversion_unknown"
    return ("parameter_binding_unknown",)


def _site_predicate(
    claims: list[ConstraintClaim],
    argument: int,
    parameter: int,
    *,
    forwarded: dict[ParameterForward, ConstraintExpr] | None,
) -> tuple[ConstraintExpr, set[str]]:
    predicate = _combine(
        "and",
        [
            _project(claim.predicate, argument, parameter, forwarded=forwarded)[0]
            for claim in claims
        ],
    )
    gaps = set()
    if (limit := _predicate_limit(predicate)) is not None:
        gaps.add(limit)
        predicate = ConstraintBoolean("true")
    elif satisfiable(predicate) == "no":
        gaps.add("unsatisfiable_incoming_constraint")
        predicate = ConstraintBoolean("true")
    elif predicate == ConstraintBoolean("true"):
        gaps.add("unconstrained_incoming_argument")
    return predicate, gaps


def _site_summary(
    graph: CodeGraph,
    node_id: str,
    site: CallSite | None,
    parameter: int,
    assumptions: tuple[str, ...],
    *,
    occurrence: tuple[str, SourceLocation | None],
    forwarded: dict[ParameterForward, ConstraintExpr] | None = None,
    edges: Sequence[CodeEdge] | None = None,
) -> SiteContribution:
    if (
        site is None
        or site.execution != "call"
        or set(site.gaps) - {"parameter_mapping_unverified", "unpacked_argument_mapping_unknown"}
    ):
        return _contribution(
            site,
            occurrence,
            node_id,
            parameter,
            ConstraintBoolean("true"),
            gaps={"incoming_call_evidence_incomplete"},
            claims=[],
        )
    claims, gaps = _accepted_claims(graph, site, assumptions, edges=edges)
    argument = _bound_argument(graph, node_id, site, parameter, assumptions)
    if argument is None:
        return _contribution(
            site,
            occurrence,
            node_id,
            parameter,
            ConstraintBoolean("true"),
            gaps=gaps | set(_binding_gaps(graph, node_id, parameter)),
            claims=claims,
        )
    predicate, predicate_gaps = _site_predicate(claims, argument, parameter, forwarded=forwarded)
    gaps.update(predicate_gaps)
    return _contribution(site, occurrence, node_id, parameter, predicate, gaps=gaps, claims=claims)


def _summary_gaps(
    graph: CodeGraph,
    node_id: str,
    has_incoming: bool,
    profiles: set[str],
    assumptions: tuple[str, ...],
    *,
    root: bool,
) -> set[str]:
    gaps = set()
    if len(profiles) > 1:
        gaps.add("conflicting_semantics_profiles")
    if f"complete_callers:{node_id}" not in assumptions and not (
        root and "complete_callers" in assumptions
    ):
        gaps.add("caller_completeness_unverified")
    gaps.update(_entrypoint_gaps(graph, node_id, assumptions))
    if not has_incoming:
        gaps.add("no_observed_incoming_calls")
    return gaps


def _entrypoint_gaps(graph: CodeGraph, node_id: str, assumptions: tuple[str, ...]) -> set[str]:
    if f"exclude_external_entrypoint:{node_id}" in assumptions:
        return set()
    gaps = {"known_external_entrypoint"} if node_id in graph.entrypoints else set()
    if any(fact.node_id == node_id for fact in graph.entrypoint_evidence.values()):
        gaps.add("entrypoint_evidence_unreviewed")
    return gaps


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


def _predicate_limit(expression: ConstraintExpr) -> str | None:
    """Bound derived expression trees before projection or JSON can expand shared routes."""
    pending = [(expression, 0)]
    size = 0
    while pending:
        current, depth = pending.pop()
        if depth > 128:
            return "summary_nesting_exceeded"
        size += 1
        if size > 16_384:
            return "summary_size_exceeded"
        if isinstance(current, ConstraintBoolean):
            pending.extend((term, depth + 1) for term in current.terms)
    return None


def _summary_from_sites(
    graph: CodeGraph,
    node_id: str,
    parameter: int,
    assumptions: tuple[str, ...],
    contributions: list[SiteContribution],
    *,
    root: bool,
) -> ConstraintSummary:
    profiles = {claim.semantics for result in contributions for claim in result.claims} | {
        semantics
        for result in contributions
        for forwarded in result.forwarded
        for semantics in forwarded.semantics
    }
    global_gaps = _summary_gaps(
        graph, node_id, bool(contributions), profiles, assumptions, root=root
    )
    gaps = global_gaps | {gap for result in contributions for gap in result.gaps}
    alternatives = [result.predicate for result in contributions]
    if global_gaps:
        alternatives.append(ConstraintBoolean("true"))
    predicate = _combine("or", alternatives)
    if (limit := _predicate_limit(predicate)) is not None:
        gaps.add(limit)
        predicate = ConstraintBoolean("true")
    proposed = set(_unblock(global_gaps, node_id))
    if not root and "complete_callers" in proposed:
        proposed.remove("complete_callers")
        proposed.add(f"complete_callers:{node_id}")
    return ConstraintSummary(
        node_id,
        parameter,
        predicate,
        assumptions,
        tuple(sorted(gaps)),
        tuple(result.call_site_id for result in contributions if result.call_site_id is not None),
        tuple(sorted(profiles)),
        "unknown" if predicate == ConstraintBoolean("true") else "conditional",
        sites=tuple(contributions),
        unblock=tuple(
            sorted(proposed | {name for result in contributions for name in result.unblock})
        ),
    )


def summarize(
    graph: CodeGraph,
    node_id: str,
    parameter: int,
    assumptions: tuple[str, ...],
    *,
    max_depth: int = 8,
) -> ConstraintSummary:
    """Summarize direct claims and explicitly attested forwarding with bounded traversal."""
    from trailmark.analysis._constraint_forwarding import summarize_forwarded

    _validate_summary_inputs(graph, node_id, parameter, assumptions, max_depth=max_depth)
    return summarize_forwarded(graph, node_id, parameter, assumptions, max_depth=max_depth)
