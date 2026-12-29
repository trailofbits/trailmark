"""Compare failure evidence without using checkout paths or absolute source positions."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from trailmark.analysis._error_handlers import _contains, exception_name
from trailmark.models.exceptions import ExceptionEventKind
from trailmark.models.nodes import NodeKind

if TYPE_CHECKING:
    from trailmark.analysis._diff_evidence import EvidenceContext
    from trailmark.models.error_trace import ErrorEvidence
    from trailmark.models.nodes import CodeUnit, SourceLocation


def _position(loc: SourceLocation) -> tuple[str, int, int, int, int]:
    """A containing span precedes every nested span, including a shared start."""
    return loc.file_path, loc.start_line, loc.start_col or 0, -loc.end_line, -(loc.end_col or 0)


def _regions(
    unit: CodeUnit,
    facts: ErrorEvidence,
    calls: dict[SourceLocation, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Represent lexical nesting once rather than copying every enclosing region per site."""
    regions: dict[SourceLocation, dict[str, Any]] = defaultdict(dict)
    for i, event in enumerate(unit.exception_events, 1):
        if event.protected_region is not None:
            regions[event.protected_region].setdefault("protected_by", []).append(i)
            if event.kind == ExceptionEventKind.HANDLER:
                regions[event.location].setdefault("handler_bodies", []).append(i)
            elif event.syntax == "resource_specification":
                # Java catches cover acquisition as well as the separate try body.
                regions[event.location].setdefault("resource_headers", []).append(i)
    for signal in facts.signals:
        if signal.action == "resource_close":
            # An initializer failure can only suppress closes of earlier resources.
            regions.setdefault(signal.location, {})
    for i, end in enumerate(facts.exits, 1):
        if end.protected_region is not None:
            regions[end.protected_region].setdefault("protected_exits", []).append(i)
        if end.body is not None:
            regions[end.body].setdefault("exit_bodies", []).append(i)
    if not regions:
        return []

    members: dict[SourceLocation, list[tuple[str, Any]]] = defaultdict(list)
    for where, call in calls.items():
        members[where].append(("calls", call))
    for name, rows in (
        ("signals", facts.signals),
        ("returns", facts.returns),
        ("diagnostics", facts.diagnostics),
    ):
        for i, row in enumerate(rows, 1):
            members[row.location].append((name, i))
    for i, event in enumerate(unit.exception_events, 1):
        if event.kind not in {ExceptionEventKind.HANDLER, ExceptionEventKind.CLEANUP}:
            members[event.location].append(("events", i))

    # Lexical regions are nested or disjoint. Several catches can cover one span.
    ordered: list[dict[str, Any]] = []
    stack: list[tuple[SourceLocation, int]] = []
    for where in sorted(regions.keys() | members.keys(), key=_position):
        while stack and not _contains(stack[-1][0], where):
            stack.pop()
        if where in regions:
            region = regions[where]
            if stack:
                region["parent"] = stack[-1][1]
            ordered.append(region)
            stack.append((where, len(ordered)))
        if stack:
            current = regions[stack[-1][0]]
            for name, value in members.get(where, []):
                current.setdefault(name, []).append(value)
    return ordered


def _type_bindings(unit: CodeUnit, facts: ErrorEvidence) -> dict[str, str]:
    """Compare the names the trace uses, without reporting unrelated imports."""
    if not unit.exception_events or not (facts.imports or facts.namespace):
        return {}
    imports = dict(facts.imports)
    names = {t.name for event in unit.exception_events for t in event.types}
    return {
        name: target
        for name in sorted(names)
        if (target := exception_name(facts, name, imports)) != name
    }


class ErrorIndex:
    """Translate location links to the same call and declaration identities as the evidence diff."""

    def __init__(self, context: EvidenceContext) -> None:
        self.graph = context.graph
        self.calls: dict[str, dict[SourceLocation, dict[str, Any]]] = defaultdict(dict)
        self.callbacks = {
            unit.location: context.nodes[key]
            for key, unit in self.graph.nodes.items()
            if unit.kind == NodeKind.FUNCTION and key in self.graph.error_evidence
        }
        for site in self.graph.call_sites.values():
            self.calls[site.caller_id][site.location] = context.sites[site.id]

    def summary(self, owner: str) -> dict[str, Any] | None:
        facts = self.graph.error_evidence.get(owner)
        if facts is None:
            return None
        unit = self.graph.nodes[owner]
        calls = self.calls.get(owner, {})
        events = {event.location: i for i, event in enumerate(unit.exception_events, 1)}
        missing = {"missing": True}
        return {
            "language": facts.language,
            "execution": facts.execution,
            "gaps": sorted(facts.gaps),
            "type_bindings": _type_bindings(unit, facts),
            "signals": [
                {
                    "action": s.action,
                    "expression": s.expression,
                    "outcome": s.outcome,
                    "confidence": s.confidence.value,
                    "error_type": s.error_type,
                }
                for s in facts.signals
            ],
            "returns": [{"index": r.index, "expression": r.expression} for r in facts.returns],
            "uses": [
                {
                    "call": calls.get(u.call, missing),
                    "index": u.index,
                    "action": u.action,
                    "output": u.output,
                    "checked": u.check is not None,
                    "expression": u.expression,
                }
                for u in facts.uses
            ],
            "exits": [
                {"event": events.get(e.block), "action": e.action, "match": e.match}
                for e in facts.exits
            ],
            "diagnostics": [
                {
                    "call": calls.get(d.location, missing),
                    "severity": d.severity,
                    "name": d.name,
                    "state": d.state,
                    "registration": calls.get(d.registration, missing) if d.registration else None,
                    "callback": self.callbacks.get(d.callback, missing) if d.callback else None,
                }
                for d in facts.diagnostics
            ],
            "awaited": [calls.get(loc, missing) for loc in facts.awaited],
            "protected_calls": [
                {"call": calls.get(loc, missing), "target": self.callbacks.get(target, missing)}
                for loc, target in facts.protected_calls
            ],
            "regions": _regions(unit, facts, calls),
        }
