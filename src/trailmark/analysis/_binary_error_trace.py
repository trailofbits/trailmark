"""Trace named failure calls through observed binary callers.

An import name is evidence of a possible operation. Nothing here decodes
exception tables, resolves indirect calls or infers source-level handlers.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.error_trace import ErrorPath, ErrorStep, ErrorTrace
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeOrigin

# Match complete symbol names and their Mach-O spellings only.
_ACTIONS = {
    "abort": "terminate",
    "__assert_fail": "terminate",
    "__assert_rtn": "terminate",
    "__cxa_throw": "throw",
    "__cxa_rethrow": "rethrow",
    "objc_exception_throw": "throw",
    "rust_begin_unwind": "panic",
    "runtime.gopanic": "panic",
}
_ACTIONS.update({"_" + symbol: action for symbol, action in _ACTIONS.items()})


def _address(edge: CodeEdge) -> int | None:
    attrs = dict(edge.attributes)
    for value in (attrs.get("callsite"), attrs.get("address")):
        if isinstance(value, str):
            try:
                value = int(value, 0)
            except ValueError:
                continue
        if type(value) is int and value >= 0:
            return value
    return None


def binary_error_trace(
    graph: CodeGraph, node_id: str, max_depth: int, max_paths: int
) -> ErrorTrace:
    """Use the same public bounds as source traces, validated by error_trace."""
    incoming: dict[str, list[CodeEdge]] = defaultdict(list)
    origins: list[ErrorStep] = []
    for edge in graph.edges:
        if edge.kind != EdgeKind.CALLS or dict(edge.attributes).get("kind") in (
            "linkage",
            "indirect",
        ):
            continue
        caller, target = graph.nodes.get(edge.source_id), graph.nodes.get(edge.target_id)
        if not caller or caller.origin != NodeOrigin.BINARY or not target:
            continue
        if target.origin == NodeOrigin.BINARY:
            incoming[target.id].append(edge)
        elif (
            target.origin != NodeOrigin.PROXY
            or dict(target.attributes).get("proxy_kind") != "external"
        ):
            continue
        if caller.id == node_id:
            symbol = dict(target.attributes).get("import_symbol") or target.name
            if isinstance(symbol, str) and symbol in _ACTIONS:
                origins.append(
                    ErrorStep(
                        caller.id,
                        caller.location,
                        _ACTIONS[symbol],
                        EdgeConfidence.UNCERTAIN,
                        expression=symbol,
                        address=_address(edge),
                    )
                )
    origins.sort(key=lambda step: (step.address is None, step.address, step.expression))
    for callers in incoming.values():
        callers.sort(key=lambda edge: (edge.source_id, _address(edge) or 0))

    def walk(index: int, steps: tuple[ErrorStep, ...]) -> Iterator[ErrorPath]:
        callers = incoming.get(steps[-1].node_id)
        if not callers:
            outcome = {"terminate": "terminated", "panic": "panic"}.get(
                steps[0].action, "graph_boundary"
            )
            yield ErrorPath(index, steps, outcome)
        elif len(steps) > max_depth:
            yield ErrorPath(index, steps, "depth_limit")
        else:
            for edge in callers:
                caller = graph.nodes[edge.source_id]
                step = ErrorStep(
                    caller.id, caller.location, "caller", edge.confidence, address=_address(edge)
                )
                if any(s.node_id == step.node_id for s in steps):
                    yield ErrorPath(index, (*steps, step), "cycle")
                else:
                    yield from walk(index, (*steps, step))

    limits: set[str] = set()
    paths: list[ErrorPath] = []
    for index, origin in enumerate(origins):
        for path in walk(index, (origin,)):
            if len(paths) == max_paths:
                limits.add("path_limit")
                break
            if path.outcome in {"cycle", "depth_limit"}:
                limits.add(path.outcome)
            paths.append(path)
        if "path_limit" in limits:
            break
    gaps = tuple(sorted(limits | {"binary_unwind_unknown"}))
    return ErrorTrace(node_id, tuple(origins), tuple(paths), (), gaps, bool(limits))
