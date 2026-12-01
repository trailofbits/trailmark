"""Gather observed calls and heuristic unresolved candidates without closing the world."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING

from trailmark.models.caller_inventory import (
    CallerCandidate,
    CallerCandidateReason,
    CallerInventory,
    CallerSite,
)
from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind, NodeOrigin

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph
    from trailmark.models.nodes import SourceLocation

type _Occurrence = tuple[str, SourceLocation | None]

_IDENTIFIER = re.compile(r"\$?[^\W\d]\w*", re.UNICODE)
_DISPATCH = {
    "php": frozenset(
        {
            "call_user_func",
            "call_user_func_array",
            "forward_static_call",
            "forward_static_call_array",
            "invoke",
            "invokeargs",
        }
    ),
    "python": frozenset({"getattr"}),
    "javascript": frozenset({"apply", "call"}),
    "typescript": frozenset({"apply", "call"}),
    "java": frozenset({"invoke"}),
}


def _head(site: CallSite) -> str:
    head = site.syntax.partition("(")[0].strip()
    return head.split()[0] if "(" not in site.syntax and head else head


def _leaf(text: str) -> str:
    names = _IDENTIFIER.findall(text)
    return names[-1] if names else ""


def _uncertain_binding(graph: CodeGraph, edge: CodeEdge) -> bool:
    unit = graph.nodes.get(edge.target_id)
    return (
        unit is None
        or unit.origin == NodeOrigin.PROXY
        or unit.kind == NodeKind.PROXY
        or edge.confidence != EdgeConfidence.CERTAIN
    )


def _dynamic(graph: CodeGraph, site: CallSite, head: str, leaf: str) -> bool:
    caller = graph.nodes.get(site.caller_id)
    names = (
        {parameter.name.removeprefix("$") for parameter in caller.parameters} if caller else set()
    )
    return (
        not head
        or "[" in head
        or "]" in head
        or leaf.startswith("$")
        or leaf in names
        or site.execution == "unknown"
    )


def _reasons(graph: CodeGraph, node_id: str, site: CallSite) -> tuple[CallerCandidateReason, ...]:
    head = _head(site)
    leaf = _leaf(head)
    target = _leaf(graph.nodes[node_id].name)
    normalized = leaf.casefold() if site.language == "php" else leaf
    wanted = target.casefold() if site.language == "php" else target
    reasons: list[CallerCandidateReason] = []
    if normalized and normalized == wanted:
        reasons.append("name_match")
    if _dynamic(graph, site, head, leaf):
        reasons.append("dynamic_callee")
    if normalized in _DISPATCH.get(site.language, ()):
        reasons.append("dispatch_primitive")
    return tuple(sorted(reasons))


def _candidates(
    graph: CodeGraph, node_id: str, edges: dict[_Occurrence, list[CodeEdge]]
) -> tuple[CallerCandidate, ...]:
    candidates = []
    for site in sorted(graph.call_sites.values(), key=lambda value: value.id):
        bindings = edges.get((site.caller_id, site.location), [])
        if any(edge.target_id == node_id for edge in bindings):
            continue
        if bindings and not any(_uncertain_binding(graph, edge) for edge in bindings):
            continue
        reasons = _reasons(graph, node_id, site)
        if reasons:
            candidates.append(CallerCandidate(site.id, site, reasons))
    return tuple(candidates)


def _visibility(graph: CodeGraph, node_id: str) -> str | None:
    attributes = dict(graph.nodes[node_id].attributes)
    value = attributes.get("php_visibility", attributes.get("visibility"))
    return value if isinstance(value, str) else None


def caller_inventory(graph: CodeGraph, node_id: str) -> CallerInventory | None:
    """Preserve confidence, reference kinds and incomplete call evidence for review."""
    if node_id not in graph.nodes:
        return None
    sites = {(site.caller_id, site.location): site for site in graph.call_sites.values()}
    bindings: dict[_Occurrence, list[CodeEdge]] = defaultdict(list)
    incoming = []
    references = []
    for edge in graph.edges:
        if edge.kind == EdgeKind.CALLS:
            bindings[edge.source_id, edge.location].append(edge)
            if edge.target_id == node_id:
                site = sites.get((edge.source_id, edge.location))
                incoming.append(CallerSite(edge, site.id if site is not None else None, site))
        elif edge.kind == EdgeKind.REFERENCES and edge.target_id == node_id:
            references.append(edge)
    return CallerInventory(
        node_id,
        tuple(incoming),
        tuple(references),
        _candidates(graph, node_id, bindings),
        graph.entrypoints.get(node_id),
        entrypoint_evidence=tuple(
            sorted(
                (fact for fact in graph.entrypoint_evidence.values() if fact.node_id == node_id),
                key=lambda fact: fact.id,
            )
        ),
        visibility=_visibility(graph, node_id),
    )
