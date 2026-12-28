"""Bounded reverse traversal from explicit failure sites through observed calls."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace

from trailmark.analysis._error_handlers import Flow, Handlers, thrown_type
from trailmark.analysis._runtime_errors import runtime_exits
from trailmark.analysis.caller_inventory import _head, _leaf, _reasons, _uncertain_binding
from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.error_trace import (
    Diagnostic,
    ErrorCandidate,
    ErrorPath,
    ErrorTrace,
    ResultUse,
    trace_language,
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
    "unknown_handler",
    "async_boundary",
    "generator_boundary",
}


class _Trace:
    def __init__(self, graph: CodeGraph, language: str, depth: int) -> None:
        self.graph = graph
        self.language = language
        self.depth = depth
        self.handlers = Handlers(graph, language)
        self.uses: dict[str, dict[tuple[SourceLocation, int | None], ResultUse]] = {}
        self.gaps: set[str] = set()
        self.visited: set[str] = set()
        self.sites = {(s.caller_id, s.location): s for s in graph.call_sites.values()}
        self.bindings: dict[tuple[str, SourceLocation], list[CodeEdge]] = defaultdict(list)
        self.incoming: dict[str, list[CodeEdge]] = defaultdict(list)
        self.protected: dict[SourceLocation, list[CallSite]] = defaultdict(list)
        self.bound: set[tuple[str, SourceLocation]] = set()
        self.callbacks: dict[SourceLocation, str] = {}
        self.named: dict[str, list[str]] = defaultdict(list)
        for key, unit in graph.nodes.items():
            if language == "lua" and key in graph.error_evidence:
                for call, target_location in graph.error_evidence[key].protected_calls:
                    if protected_site := self.sites.get((key, call)):
                        self.protected[target_location].append(protected_site)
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
            if (
                language == "lua"
                and dict(edge.attributes).get("deferred")
                and any(
                    site.caller_id == edge.source_id
                    and site.arguments
                    and site.arguments[0].location == edge.location
                    for site in self.protected.get(target.location, ())
                )
            ):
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
            if trace_language(site.language) != self.language:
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
        unit = self.graph.nodes[owner]
        if self.language == "rego" and unit.origin == NodeOrigin.SYNTHETIC:
            for edge in self.graph.edges:
                if (
                    edge.source_id == owner
                    and dict(edge.attributes).get("rego_clause")
                    and edge.target_id in self.graph.error_evidence
                    and self.graph.nodes[edge.target_id].name == "$clause"
                    and self.graph.nodes[edge.target_id].origin == NodeOrigin.SOURCE
                ):
                    yield from self.origins(edge.target_id)
        for returned in facts.returns:
            if self.language == "bash" and (owner, returned.location) in self.bound:
                continue
            yield Flow((), result=returned.index).step(
                owner,
                returned.location,
                "return_error",
                EdgeConfidence.UNCERTAIN
                if self.language in {"c", "cpp", "objc", "bash"}
                else EdgeConfidence.INFERRED,
                expression=returned.expression,
            )
        for signal in facts.signals:
            if (
                signal.confidence == EdgeConfidence.UNCERTAIN
                and (owner, signal.location) in self.bound
            ):
                continue
            site = self.sites.get((owner, signal.location))
            if signal.action == "assert":
                self.gaps.add("assertion_settings_unknown")
            if signal.action == "reject":
                self.gaps.add("promise_binding_unknown")
            yield Flow((), signal.error_type, outcome=signal.outcome).step(
                owner,
                signal.location,
                signal.action,
                signal.confidence,
                expression=signal.expression,
                site=site.id if site else None,
            )
        for event in unit.exception_events:
            key = owner, event.location
            if event.confidence == EdgeConfidence.UNCERTAIN and key in self.bound:
                continue
            site = self.sites.get(key)
            flow = Flow((), thrown_type(facts, event))
            confidence = event.confidence
            if event.kind == ExceptionEventKind.TERMINATE:
                if (
                    site
                    and self.language in {"c", "bash"}
                    and site.arguments
                    and site.arguments[0].expression in {"0", "EXIT_SUCCESS"}
                ):
                    continue
                action = "terminate"
            elif event.kind == ExceptionEventKind.RAISE:
                action = "panic" if self.language in {"go", "rust"} else "throw"
            elif event.kind == ExceptionEventKind.RETHROW:
                action = "rethrow"
            elif event.kind == ExceptionEventKind.PROPAGATE:
                if self.language in {"rust", "zig"}:
                    if self.language == "rust":
                        name = unit.return_type.name if unit.return_type else ""
                        base = name.split("<", 1)[0].strip().rsplit("::", 1)[-1]
                        if base == "Option":
                            continue
                        if base != "Result":
                            confidence = EdgeConfidence.UNCERTAIN
                            self.gaps.add("unknown_try_residual")
                    action = "propagate"
                    flow = Flow((), result=0)
                elif self.language in {"c", "ruby"}:
                    action = "nonlocal_jump"
                else:
                    continue
            else:
                continue
            yield flow.step(
                owner,
                event.location,
                action,
                confidence,
                expression=event.expression,
                site=site.id if site else None,
            )
        for d in facts.diagnostics:
            if (owner, d.location) not in self.bound:
                yield self._diagnostic(owner, d)

    def _use(self, site: CallSite, flow: Flow) -> Flow:
        # A Go statement can discard any result slot. A Swift try? only
        # intercepts thrown errors, even when the same call returns a Result.
        if flow.result is None and self.language not in {"go", "swift"}:
            return flow
        if site.caller_id not in self.uses:
            facts = self.graph.error_evidence[site.caller_id]
            self.uses[site.caller_id] = {(u.call, u.index): u for u in facts.uses}
        uses = self.uses[site.caller_id]
        use = uses.get((site.location, flow.result))
        if self.language == "go" and use is None:
            use = uses.get((site.location, None))
        if flow.result is None and (
            not use or use.action not in {"go", "defer", "optional", "forced"}
        ):
            return flow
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
            "panic": "panic",
            "optional": "optional",
            "forced": "panic",
            "tested": "tested",
        }
        return replace(flow, outcome=outcomes.get(use.action, "unknown_result_use"))

    def walk(
        self, owner: str, loc: SourceLocation, flow: Flow, stack: tuple[str, ...]
    ) -> Iterator[Flow]:
        self.gaps.update(self.graph.error_evidence[owner].gaps)
        action = flow.steps[0].action
        if self.language == "bash" and any(
            e.kind == ExceptionEventKind.HANDLER for e in self.graph.nodes[owner].exception_events
        ):
            self.gaps.add("trap_execution_unknown")
        if flow.outcome:
            yield flow
            return
        if (
            action in {"panic", "nonlocal_jump"}
            or self.language in {"r", "haskell"}
            or (flow.result is not None and self.language == "zig")
        ):
            local = runtime_exits(self.graph, owner, loc, flow, self.sites, self.bound, self.gaps)
        elif flow.result is not None or action == "terminate" or (action == "reject" and not stack):
            local = iter((flow,))
        else:
            local = self.handlers.unwind(owner, loc, flow)
        for route in local:
            if route.outcome:
                yield route
                continue
            if self.language == "cpp" and route.result is None:
                boundary_event = next(
                    (
                        e
                        for e in self.graph.nodes[owner].exception_events
                        if e.kind == ExceptionEventKind.DECLARES
                        and e.expression in {"noexcept", "noexcept(true)", "throw()"}
                    ),
                    None,
                )
                if boundary_event:
                    yield replace(
                        route.step(owner, boundary_event.location, "noexcept"), outcome="terminated"
                    )
                    continue
            self.visited.add(owner)
            calls = self.incoming.get(owner)
            protected = self.protected.get(self.graph.nodes[owner].location)
            if not calls and not protected:
                boundary = {"terminate": "terminated", "panic": "panic"}.get(
                    action, "graph_boundary"
                )
                yield replace(route, outcome=boundary)
                continue
            if len(stack) >= self.depth:
                yield replace(route, outcome="depth_limit")
                continue
            for wrapper in protected or ():
                self.gaps.add("protected_call_binding_unknown")
                handled = route.step(
                    wrapper.caller_id,
                    wrapper.location,
                    "protected_call",
                    EdgeConfidence.UNCERTAIN,
                    site=wrapper.id,
                    expression=wrapper.syntax,
                )
                yield replace(handled, outcome="caught")
            for edge in calls or ():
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
                    or trace_language(site.language) != self.language
                    or "parser_language" in dict(self.graph.nodes[caller].attributes)
                ):
                    yield replace(step, outcome="unsupported_boundary")
                elif site.execution != "call" or dict(edge.attributes).get("deferred"):
                    yield replace(step, outcome="unknown_execution")
                elif site.id in stack:
                    yield replace(step, outcome="cycle")
                else:
                    self.gaps.update(site.gaps)
                    execution = self.graph.error_evidence[owner].execution
                    if execution == "generator":
                        yield replace(step, outcome="generator_boundary")
                        continue
                    if (
                        execution == "async" or (action == "reject" and not stack)
                    ) and site.location not in facts.awaited:
                        yield replace(step, outcome="async_boundary")
                        continue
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
    if graph.nodes[node_id].origin == NodeOrigin.BINARY:
        from trailmark.analysis._binary_error_trace import binary_error_trace

        return binary_error_trace(graph, node_id, max_depth, max_paths)
    facts = graph.error_evidence.get(node_id)
    if not facts or "parser_language" in dict(graph.nodes[node_id].attributes):
        return ErrorTrace(node_id, (), (), (), ("unsupported_or_missing_error_evidence",), False)
    return _Trace(graph, facts.language, max_depth).report(node_id, max_paths)
