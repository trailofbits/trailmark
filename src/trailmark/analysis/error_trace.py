"""Bounded reverse traversal from explicit failure sites through observed calls."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace

from trailmark.analysis._error_handlers import Flow, Handlers, thrown_type
from trailmark.analysis.caller_inventory import _head, _leaf, _reasons, _uncertain_binding
from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.error_trace import (
    Diagnostic,
    ErrorCandidate,
    ErrorPath,
    ErrorTrace,
)
from trailmark.models.exceptions import ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, NodeOrigin, SourceLocation

_UNKNOWN = {
    "unknown_handler_exit",
    "unknown_result_use",
    "unknown_diagnostic",
    "missing_call_site",
    "unsupported_boundary",
    "unknown_execution",
    "cycle",
    "depth_limit",
    "unknown_callback",
}


class _Trace:
    def __init__(self, graph: CodeGraph, language: str, depth: int) -> None:
        self.graph = graph
        self.language = language
        self.depth = depth
        self.handlers = Handlers(graph, language)
        self.gaps: set[str] = set()
        self.visited: set[str] = set()
        self.sites = {(s.caller_id, s.location): s for s in graph.call_sites.values()}
        self.bindings: dict[tuple[str, SourceLocation], list[CodeEdge]] = defaultdict(list)
        self.incoming: dict[str, list[CodeEdge]] = defaultdict(list)
        self.bound: set[tuple[str, SourceLocation]] = set()
        self.callbacks: dict[SourceLocation, str] = {}
        self.named: dict[str, list[str]] = defaultdict(list)
        for key, unit in graph.nodes.items():
            if (
                unit.kind == NodeKind.FUNCTION
                and language == "php"
                and (key in graph.error_evidence and graph.error_evidence[key].language == "php")
            ):
                self.callbacks[unit.location] = key
                self.named[key.rsplit(":", 1)[-1].lower()].append(key)
        for edge in graph.edges:
            if edge.kind != EdgeKind.CALLS or edge.source_id not in graph.nodes:
                continue
            if edge.location:
                self.bindings[edge.source_id, edge.location].append(edge)
            target = graph.nodes.get(edge.target_id)
            if not target or target.origin == NodeOrigin.PROXY:
                continue
            self.incoming[edge.target_id].append(edge)
            if edge.location:
                self.bound.add((edge.source_id, edge.location))
        for calls in self.incoming.values():
            calls.sort(
                key=lambda e: (
                    e.source_id,
                    e.location.start_line if e.location else 0,
                    (e.location.start_col or 0) if e.location else 0,
                    e.confidence.value,
                )
            )

    def _candidates(self) -> Iterator[ErrorCandidate]:
        """Match all visited functions in one pass over potential caller sites."""
        by_name: dict[str, list[str]] = defaultdict(list)
        targets = sorted(self.visited)
        for key in targets:
            name = _leaf(self.graph.nodes[key].name)
            by_name[name.casefold() if self.language == "php" else name].append(key)
        for site in sorted(self.sites.values(), key=lambda s: s.id):
            if site.language != self.language:
                continue
            edges = self.bindings.get((site.caller_id, site.location), [])
            if edges and not any(_uncertain_binding(self.graph, edge) for edge in edges):
                continue
            name = _leaf(_head(site))
            possible = (
                targets
                if _reasons(self.graph, "", site)
                else by_name.get(name.casefold() if self.language == "php" else name, [])
            )
            for key in possible:
                if any(edge.target_id == key for edge in edges):
                    continue
                reasons = _reasons(self.graph, _leaf(self.graph.nodes[key].name), site)
                if reasons:
                    yield ErrorCandidate(key, site.caller_id, site.id, site.location, reasons)

    def _diagnostic(self, owner: str, d: Diagnostic) -> Flow:
        site = self.sites.get((owner, d.location))
        flow = Flow(()).step(
            owner,
            d.location,
            "diagnostic",
            EdgeConfidence.UNCERTAIN,
            site=site.id if site else None,
            expression=site.syntax if site else None,
            severity=d.severity,
        )
        if d.registration:
            registration = self.sites.get((owner, d.registration))
            flow = flow.step(
                owner,
                d.registration,
                "registration",
                site=registration.id if registration else None,
            )
            if (owner, d.registration) in self.bound:
                return replace(flow, outcome="unknown_callback")
        if d.state == "unknown" or d.severity == "unknown":
            return replace(flow, outcome="unknown_diagnostic")
        if d.state == "ambient":
            self.gaps.add("ambient_error_handler_unknown")
        if d.state == "local":
            callback = self.callbacks.get(d.callback) if d.callback else None
            if d.name:
                matches = self.named.get(d.name.lstrip("\\").replace("\\", ".").lower(), [])
                callback = matches[0] if len(matches) == 1 else None
            if not callback or callback not in self.graph.error_evidence:
                return replace(flow, outcome="unknown_callback")
            flow = self.handlers.callback(callback, flow)
            if flow.outcome != "default":
                return flow
        return replace(flow, outcome="terminated" if d.severity == "E_USER_ERROR" else "continued")

    def origins(self, owner: str) -> Iterator[Flow]:
        facts = self.graph.error_evidence[owner]
        self.gaps.update(facts.gaps)
        if self.language == "go":
            for returned in facts.returns:
                yield Flow((), result=returned.index).step(
                    owner, returned.location, "return_error", expression=returned.expression
                )
            if self.graph.nodes[owner].exception_events:
                self.gaps.add("panic_and_defer_unmodeled")
            return
        for event in self.graph.nodes[owner].exception_events:
            if event.kind == ExceptionEventKind.RAISE:
                yield Flow((), thrown_type(facts, event)).step(
                    owner, event.location, "throw", event.confidence, expression=event.expression
                )
        for d in facts.diagnostics:
            if (owner, d.location) not in self.bound:
                yield self._diagnostic(owner, d)

    def _use(self, site: CallSite, flow: Flow) -> Flow:
        facts = self.graph.error_evidence[site.caller_id]
        use = next(
            (u for u in facts.uses if u.call == site.location and u.index in {None, flow.result}),
            None,
        )
        if not use:
            return replace(flow, outcome="unknown_result_use")
        if use.check:
            flow = flow.step(site.caller_id, use.check, "check")
        if use.output is not None:
            flow = replace(flow, result=use.output)
        flow = flow.step(site.caller_id, use.location, use.action, expression=use.expression)
        if use.action in {"forward", "wrap", "replace"}:
            return flow
        outcomes = {
            "discard": "discarded",
            "consume": "consumed",
            "go": "goroutine",
            "defer": "deferred",
        }
        return replace(flow, outcome=outcomes.get(use.action, "unknown_result_use"))

    def walk(
        self, owner: str, loc: SourceLocation, flow: Flow, stack: tuple[str, ...]
    ) -> Iterator[Flow]:
        self.gaps.update(self.graph.error_evidence[owner].gaps)
        local = (
            iter((flow,))
            if flow.outcome or self.language == "go"
            else self.handlers.unwind(owner, loc, flow)
        )
        for route in local:
            if route.outcome:
                yield route
                continue
            self.visited.add(owner)
            calls = self.incoming.get(owner)
            if not calls:
                yield replace(route, outcome="graph_boundary")
                continue
            if len(stack) >= self.depth:
                yield replace(route, outcome="depth_limit")
                continue
            for edge in calls:
                caller = edge.source_id
                site = self.sites.get((caller, edge.location)) if edge.location else None
                step = route.step(
                    caller,
                    edge.location or self.graph.nodes[caller].location,
                    "caller",
                    edge.confidence,
                    site=site.id if site else None,
                )
                facts = self.graph.error_evidence.get(caller)
                if not site:
                    yield replace(step, outcome="missing_call_site")
                elif (
                    not facts
                    or facts.language != self.language
                    or site.language != self.language
                    or "parser_language" in dict(self.graph.nodes[caller].attributes)
                ):
                    yield replace(step, outcome="unsupported_boundary")
                elif site.execution != "call" or dict(edge.attributes).get("deferred"):
                    yield replace(step, outcome="unknown_execution")
                elif site.id in stack:
                    yield replace(step, outcome="cycle")
                else:
                    self.gaps.update(site.gaps)
                    if self.language == "go":
                        step = self._use(site, step)
                    yield from self.walk(caller, site.location, step, (*stack, site.id))

    def report(self, owner: str, limit: int) -> ErrorTrace:
        origins = sorted(
            self.origins(owner),
            key=lambda f: (f.steps[0].location.start_line, f.steps[0].location.start_col or 0),
        )
        paths = []
        truncated = False
        for index, flow in enumerate(origins):
            for route in self.walk(owner, flow.steps[0].location, flow, ()):
                if len(paths) == limit:
                    self.gaps.add("path_limit")
                    truncated = True
                    break
                outcome = route.outcome or "unknown"
                if outcome in _UNKNOWN:
                    self.gaps.add(outcome)
                if outcome in {"depth_limit", "cycle"}:
                    truncated = True
                if any(
                    s.action == "possible_bypass"
                    or (s.action == "catch" and s.confidence == EdgeConfidence.UNCERTAIN)
                    for s in route.steps
                ):
                    self.gaps.add("uncertain_handler_match")
                paths.append(ErrorPath(index, route.steps, outcome))
            if "path_limit" in self.gaps:
                break
        candidates = []
        if self.visited:
            for candidate in self._candidates():
                if len(candidates) == limit:
                    self.gaps.add("candidate_limit")
                    truncated = True
                    break
                candidates.append(candidate)
        if candidates:
            self.gaps.add("unresolved_callers")
        return ErrorTrace(
            owner,
            tuple(f.steps[0] for f in origins),
            tuple(paths),
            tuple(candidates),
            tuple(sorted(self.gaps)),
            truncated,
        )


def validate_limits(max_depth: int, max_paths: int) -> None:
    if type(max_depth) is not int or not 0 <= max_depth <= 32:
        raise ValueError("max_depth must be between 0 and 32")
    if type(max_paths) is not int or max_paths < 1:
        raise ValueError("max_paths must be positive")


def error_trace(
    graph: CodeGraph, node_id: str, *, max_depth: int = 8, max_paths: int = 100
) -> ErrorTrace | None:
    """Trace errors without changing the graph or treating candidate callers as edges."""
    validate_limits(max_depth, max_paths)
    if node_id not in graph.nodes:
        return None
    facts = graph.error_evidence.get(node_id)
    if not facts or "parser_language" in dict(graph.nodes[node_id].attributes):
        return ErrorTrace(node_id, (), (), (), ("unsupported_or_missing_error_evidence",), False)
    return _Trace(graph, facts.language, max_depth).report(node_id, max_paths)
