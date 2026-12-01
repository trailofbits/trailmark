"""Source-local freshness and bounded relocation hints for constraint claims."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING

from trailmark.models.constraints import CallArgument, CallSite, ClaimDependencies, ConstraintClaim
from trailmark.models.edges import CodeEdge, EdgeKind

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph
    from trailmark.models.nodes import Parameter


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _operand(argument: CallArgument | None) -> dict[str, object] | None:
    if argument is None:
        return None
    return {
        "index": argument.index,
        "expression": argument.expression,
        "expression_bytes": argument.expression_bytes,
        "kind": argument.kind,
        "name": argument.name,
    }


def _edges(graph: CodeGraph, site: CallSite) -> list[CodeEdge]:
    return [
        edge
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS
        and edge.source_id == site.caller_id
        and edge.location == site.location
    ]


def _signatures(graph: CodeGraph, edges: Sequence[CodeEdge]) -> list[object]:
    return [_signature(graph, target) for target in sorted({edge.target_id for edge in edges})]


def _signature(graph: CodeGraph, target: str) -> dict[str, object]:
    unit = graph.nodes.get(target)
    profile = graph.parameter_bindings.get(target)
    if unit is not None:
        _validate_signature_depth(unit.parameters)
    return {
        "target": target,
        "kind": unit.kind.value if unit is not None else None,
        "parameters": [asdict(parameter) for parameter in unit.parameters] if unit else None,
        "bindings": [asdict(slot) for slot in profile] if profile is not None else None,
    }


def _validate_signature_depth(parameters: tuple[Parameter, ...]) -> None:
    pending = [
        (parameter.type_ref, 0) for parameter in parameters if parameter.type_ref is not None
    ]
    while pending:
        reference, depth = pending.pop()
        if depth > 128:
            raise ValueError("Constraint signature nesting exceeds 128")
        pending.extend((argument, depth + 1) for argument in reference.generic_args)


def signature_digest(graph: CodeGraph, node_id: str) -> str:
    """Capture one known declaration's kind, parameters and binding profile."""
    if node_id not in graph.nodes:
        raise ValueError("Unknown precondition declaration")
    return _digest(_signature(graph, node_id))


def claim_dependencies(
    graph: CodeGraph, site: CallSite, *, edges: Sequence[CodeEdge] | None = None
) -> ClaimDependencies:
    """Hash observed syntax and binding facts without checkout paths or unrelated state."""
    bindings = _edges(graph, site) if edges is None else edges
    call = {
        "syntax": site.syntax,
        "syntax_bytes": site.syntax_bytes,
        "receiver": _operand(site.receiver),
        "operands": [_operand(argument) for argument in site.arguments],
        "execution": site.execution,
        "gaps": sorted(site.gaps),
    }
    targets = sorted(
        (edge.target_id, edge.confidence.value, bool(dict(edge.attributes).get("deferred")))
        for edge in bindings
    )
    signatures = {
        "caller": _signature(graph, site.caller_id),
        "targets": _signatures(graph, bindings),
    }
    return ClaimDependencies(_digest(call), _digest(targets), _digest(signatures))


def stale_reasons(
    graph: CodeGraph, claim: ConstraintClaim, *, current: ClaimDependencies | None = None
) -> tuple[str, ...]:
    """Explain every changed dependency, comparing against this graph's source receipts."""
    site = graph.call_sites.get(claim.call_site_id)
    if site is None:
        reasons = {"call_site_missing"}
    else:
        current = claim_dependencies(graph, site) if current is None else current
        reasons = _changed_dependencies(claim.dependencies, current)
    return tuple(sorted(reasons | _evidence_reasons(graph, claim)))


def _changed_dependencies(expected: ClaimDependencies, current: ClaimDependencies) -> set[str]:
    return {
        reason
        for field, reason in (
            ("call_site", "call_site_changed"),
            ("bindings", "binding_changed"),
            ("signatures", "signature_changed"),
        )
        if getattr(expected, field) != getattr(current, field)
    }


def _evidence_reasons(graph: CodeGraph, claim: ConstraintClaim) -> set[str]:
    reasons = set()
    for evidence in claim.evidence:
        digest = graph.source_digests.get(evidence.location.file_path)
        if digest is None:
            reasons.add("evidence_file_missing")
        elif digest != evidence.source_sha256:
            reasons.add("evidence_file_changed")
    return reasons


def _caller_name(node_id: str) -> str:
    suffix = node_id.partition(":")[2]
    local = suffix[1:] if suffix.startswith(":") else node_id
    return local.partition(":")[2] or local


def _candidate_evidence(
    graph: CodeGraph, site: CallSite, callees: tuple[str, ...], operands: tuple[str, ...]
) -> bool:
    targets = {_caller_name(edge.target_id) for edge in _edges(graph, site)}
    values = {argument.expression for argument in site.arguments}
    return bool(targets.intersection(map(_caller_name, callees)) or values.intersection(operands))


def relocation_candidates(
    graph: CodeGraph,
    *,
    caller_id: str,
    source_key: tuple[str, str],
    callees: tuple[str, ...] = (),
    operands: tuple[str, ...] = (),
    line: int = 1,
) -> tuple[CallSite, ...]:
    """Suggest at most five nearby matching occurrences without activating any claim."""
    sites = (
        site
        for site in graph.call_sites.values()
        if site.source_key == source_key and _caller_name(site.caller_id) == _caller_name(caller_id)
    )
    matches = [site for site in sites if _candidate_evidence(graph, site, callees, operands)]
    return tuple(
        sorted(matches, key=lambda site: (abs(site.location.start_line - line), site.id))[:5]
    )
