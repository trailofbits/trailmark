"""Unwind one lexical frame at a time. A catch and its siblings share a try body."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.error_trace import ErrorEvidence, ErrorStep
from trailmark.models.exceptions import ExceptionEvent, ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation

_JAVA = {
    "Error": "Throwable",
    "Exception": "Throwable",
    "RuntimeException": "Exception",
    "IOException": "Exception",
    "FileNotFoundException": "IOException",
    "EOFException": "IOException",
    "SQLException": "Exception",
    "IllegalArgumentException": "RuntimeException",
    "IllegalStateException": "RuntimeException",
    "NullPointerException": "RuntimeException",
    "ArithmeticException": "RuntimeException",
    "IndexOutOfBoundsException": "RuntimeException",
    "AssertionError": "Error",
}
_PHP = {
    "error": "throwable",
    "exception": "throwable",
    "errorexception": "exception",
    "runtimeexception": "exception",
    "logicexception": "exception",
    "invalidargumentexception": "logicexception",
    "unexpectedvalueexception": "runtimeexception",
    "typeerror": "error",
    "argumentcounterror": "typeerror",
    "valueerror": "error",
    "arithmeticerror": "error",
    "divisionbyzeroerror": "arithmeticerror",
    "parseerror": "error",
}


@dataclass(frozen=True)
class Flow:
    steps: tuple[ErrorStep, ...]
    error_type: str | None = None
    result: int | None = None
    outcome: str | None = None

    def step(
        self,
        node_id: str,
        location: SourceLocation,
        action: str,
        confidence: EdgeConfidence = EdgeConfidence.INFERRED,
        *,
        site: str | None = None,
        expression: str | None = None,
        severity: str | None = None,
    ) -> Flow:
        step = ErrorStep(
            node_id,
            location,
            action,
            confidence,
            site,
            expression,
            self.error_type,
            self.result,
            severity,
        )
        return replace(self, steps=(*self.steps, step))


def _contains(outer: SourceLocation, inner: SourceLocation) -> bool:
    return (
        outer.file_path == inner.file_path
        and (outer.start_line, outer.start_col or 0) <= (inner.start_line, inner.start_col or 0)
        and (inner.end_line, inner.end_col or 0) <= (outer.end_line, outer.end_col or 0)
    )


def _name(facts: ErrorEvidence, name: str) -> str:
    if facts.language == "php":
        if name.startswith("\\"):
            return name[1:]
        first, sep, rest = name.partition("\\")
        alias = dict(facts.imports).get(first.lower())
        if alias:
            return alias + sep + rest
        return facts.namespace + "\\" + name if facts.namespace else name
    return dict(facts.imports).get(name, name)


def thrown_type(facts: ErrorEvidence, event: ExceptionEvent) -> str | None:
    return _name(facts, event.types[0].name) if len(event.types) == 1 else None


def _key(name: str, language: str) -> str:
    if language == "php":
        return name.replace(".", "\\").lower()
    prefix, _, simple = name.rpartition(".")
    if prefix in {"java.lang", "java.io", "java.sql"} and simple in _JAVA.keys() | {"Throwable"}:
        return simple
    return name


class Handlers:
    def __init__(self, graph: CodeGraph, language: str) -> None:
        self.graph = graph
        self.language = language
        self.bases: dict[str, set[str]] = defaultdict(set)
        self.builtins = _PHP if language == "php" else _JAVA
        self.root = "throwable" if language == "php" else "Throwable"
        for edge in graph.edges:
            if edge.kind != EdgeKind.INHERITS or edge.source_id not in graph.error_evidence:
                continue
            if graph.error_evidence[edge.source_id].language != language:
                continue
            source = edge.source_id.rsplit(":", 1)[-1]
            base = edge.target_id.rsplit(":", 1)[-1]
            if language == "java":
                base = _name(graph.error_evidence[edge.source_id], base)
            self.bases[_key(source, language)].add(_key(base, language))

    def _match(self, actual: str | None, expected: str) -> bool | None:
        wanted = _key(expected, self.language)
        if wanted == self.root:
            return True
        if not actual:
            return None
        current = _key(actual, self.language)
        seen = set()
        while current not in seen:
            if current == wanted:
                return True
            if current == self.root:
                return False
            seen.add(current)
            parents = self.bases.get(current)
            if parents:
                if len(parents) != 1:
                    return None
                current = next(iter(parents))
            elif current in self.builtins:
                current = self.builtins[current]
            else:
                return None
        return None

    def _exit(
        self,
        owner: str,
        block: SourceLocation,
        flow: Flow,
        *,
        cleanup: bool = False,
        callback: bool = False,
    ) -> Flow:
        facts = self.graph.error_evidence[owner]
        end = next((e for e in facts.exits if e.block == block), None)
        if end is None or end.action == "unknown":
            return replace(flow, outcome="unknown_handler_exit")
        if end.action == "fallthrough":
            return flow if cleanup else replace(flow, outcome="continued" if callback else "caught")
        if end.action == "rethrow":
            return flow.step(owner, end.location, "rethrow")
        if end.action == "throw":
            event = next(
                (
                    e
                    for e in self.graph.nodes[owner].exception_events
                    if e.location == end.location and e.kind == ExceptionEventKind.RAISE
                ),
                None,
            )
            if not event:
                return replace(flow, outcome="unknown_handler_exit")
            new = replace(flow, error_type=thrown_type(facts, event), outcome=None)
            return new.step(
                owner, end.location, "throw" if callback else "replace", expression=event.expression
            )
        if end.action == "exit":
            return replace(flow.step(owner, end.location, "exit"), outcome="terminated")
        outcome = "suppressed" if cleanup else "returned"
        if callback:
            outcome = "default" if end.action == "false" else "continued"
        return replace(flow.step(owner, end.location, "return"), outcome=outcome)

    def callback(self, owner: str, flow: Flow) -> Flow:
        location = self.graph.nodes[owner].location
        return self._exit(owner, location, flow.step(owner, location, "callback"), callback=True)

    def _dispatch(self, owner: str, flow: Flow, clauses: list[ExceptionEvent]) -> Iterator[Flow]:
        facts = self.graph.error_evidence[owner]
        for clause in clauses:
            matches = [self._match(flow.error_type, _name(facts, t.name)) for t in clause.types]
            if matches and all(match is False for match in matches):
                continue
            known = True in matches
            confidence = EdgeConfidence.INFERRED if known else EdgeConfidence.UNCERTAIN
            caught = flow.step(
                owner, clause.location, "catch", confidence, expression=clause.expression
            )
            yield self._exit(owner, clause.location, caught)
            if known:
                return
            flow = flow.step(
                owner, clause.location, "possible_bypass", confidence, expression=clause.expression
            )
        yield flow

    def unwind(self, owner: str, location: SourceLocation, flow: Flow) -> Iterator[Flow]:
        """Use a stack of lazy iterators so the path limit also bounds ambiguous matches."""
        groups: dict[SourceLocation, list[ExceptionEvent]] = defaultdict(list)
        for event in self.graph.nodes[owner].exception_events:
            if event.protected_region:
                groups[event.protected_region].append(event)
        frames = []
        for region, events in groups.items():
            catches = [e for e in events if e.kind == ExceptionEventKind.HANDLER]
            cleanup = next((e for e in events if e.kind == ExceptionEventKind.CLEANUP), None)
            if _contains(region, location):
                frames.append((region, catches, cleanup))
            elif cleanup and any(_contains(e.location, location) for e in catches):
                frames.append((region, [], cleanup))
        frames.sort(key=lambda item: (item[0].start_line, item[0].start_col or 0), reverse=True)
        stack = [iter((flow,))]
        while stack:
            current = next(stack[-1], None)
            if current is None:
                stack.pop()
                continue
            index = len(stack) - 1
            if index:
                cleanup = frames[index - 1][2]
                if cleanup and current.outcome not in {"unknown_handler_exit", "terminated"}:
                    current = self._exit(
                        owner,
                        cleanup.location,
                        current.step(owner, cleanup.location, "finally"),
                        cleanup=True,
                    )
            if index == len(frames) or current.outcome in {
                "caught",
                "terminated",
                "unknown_handler_exit",
            }:
                yield current
                continue
            catches = frames[index][1]
            stack.append(
                iter((current,)) if current.outcome else self._dispatch(owner, current, catches)
            )
