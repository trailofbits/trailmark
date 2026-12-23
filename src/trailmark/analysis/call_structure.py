"""Compute function and module groups from the same resolved source calls."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

import rustworkx as rx

from trailmark.models.call_structure import CallGroup, CallMetrics, CallStructure
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph

type _Pair = tuple[str, str]

# Preserve root::module prefixes and qualified names such as module:Type::method.
_SEPARATOR = re.compile(r"(?<!:):(?!:)")


def _module_id(unit: CodeUnit, modules: set[tuple[str, str]]) -> str | None:
    """Prefer the defining file's module, even for methods attached to a type elsewhere."""
    prefix = None
    for separator in _SEPARATOR.finditer(unit.id):
        candidate = unit.id[: separator.start()]
        if (unit.location.file_path, candidate) in modules:
            return candidate
        # Hand-built graphs can have qualified IDs without explicit module nodes.
        if prefix is None:
            prefix = candidate
    return prefix


def _module_calls(
    pairs: set[_Pair], owners: dict[str, str | None]
) -> Iterator[tuple[str, str, _Pair]]:
    for pair in pairs:
        source, target = owners[pair[0]], owners[pair[1]]
        if source is not None and target is not None:
            yield source, target, pair


def _groups(links: Iterable[tuple[str, str, _Pair]]) -> tuple[CallGroup, ...]:
    """Keep the original function pairs on each edge, including parallel module links."""
    graph: rx.PyDiGraph[str, _Pair] = rx.PyDiGraph(multigraph=True)
    indices: dict[str, int] = {}
    for source, target, pair in links:
        if source == target:
            continue
        for name in (source, target):
            if name not in indices:
                indices[name] = graph.add_node(name)
        graph.add_edge(indices[source], indices[target], pair)

    groups = []
    for component in rx.strongly_connected_components(graph):
        if len(component) == 1:
            continue
        members = set(component)
        calls = (
            pair
            for index in component
            for _, target, pair in graph.out_edges(index)
            if target in members
        )
        names = tuple(sorted(graph[index] for index in component))
        groups.append(CallGroup(names, tuple(sorted(calls))))
    return tuple(sorted(groups, key=lambda group: (-len(group.members), group.members)))


def call_structure(graph: CodeGraph) -> CallStructure:
    """Collapse call sites after checking confidence on each individual edge."""
    functions = {
        key: unit
        for key, unit in graph.nodes.items()
        if unit.origin == NodeOrigin.SOURCE and unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    }
    modules = {
        (unit.location.file_path, key)
        for key, unit in graph.nodes.items()
        if unit.kind == NodeKind.MODULE and unit.origin == NodeOrigin.SOURCE
    }
    owners = {key: _module_id(unit, modules) for key, unit in functions.items()}
    pairs = {
        (edge.source_id, edge.target_id)
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS
        and edge.confidence in {EdgeConfidence.CERTAIN, EdgeConfidence.INFERRED}
        and edge.source_id in functions
        and edge.target_id in functions
    }
    callers: Counter[str] = Counter()
    callees: Counter[str] = Counter()
    for source, target in pairs:
        if source != target:
            callers[target] += 1
            callees[source] += 1
    metrics = [
        CallMetrics(
            node_id=key,
            module_id=owners[key],
            location=unit.location,
            cyclomatic_complexity=unit.cyclomatic_complexity,
            caller_count=callers[key],
            callee_count=callees[key],
            self_recursive=(key, key) in pairs,
        )
        for key, unit in functions.items()
    ]
    metrics.sort(
        key=lambda row: (
            row.cyclomatic_complexity is None,
            -(row.cyclomatic_complexity or 0),
            row.node_id,
        )
    )
    return CallStructure(
        resolved_call_pairs=len(pairs),
        functions=tuple(metrics),
        recursive_groups=_groups((s, t, (s, t)) for s, t in pairs),
        module_cycles=_groups(_module_calls(pairs, owners)),
    )
