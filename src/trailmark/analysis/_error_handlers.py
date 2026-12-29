"""Unwind one lexical frame at a time. A catch and its siblings share a try body."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace

from trailmark._erlang_atoms import erlang_atom, erlang_callee
from trailmark.analysis._python_exceptions import _BUILTIN_EXCEPTIONS
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.error_trace import ErrorEvidence, ErrorStep
from trailmark.models.exceptions import ExceptionEvent, ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation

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
_PYTHON = {
    **dict.fromkeys(_BUILTIN_EXCEPTIONS - {"BaseException", "ExceptionGroup"}, "Exception"),
    **dict.fromkeys(
        ["Exception", "BaseExceptionGroup", "KeyboardInterrupt", "SystemExit", "GeneratorExit"],
        "BaseException",
    ),
    **dict.fromkeys(
        ["OverflowError", "FloatingPointError", "ZeroDivisionError"], "ArithmeticError"
    ),
    **dict.fromkeys(["IndexError", "KeyError"], "LookupError"),
    **dict.fromkeys(
        ["NotImplementedError", "RecursionError", "PythonFinalizationError"], "RuntimeError"
    ),
    **dict.fromkeys(
        ["UnicodeDecodeError", "UnicodeEncodeError", "UnicodeTranslateError"], "UnicodeError"
    ),
    **dict.fromkeys(
        [name for name in _BUILTIN_EXCEPTIONS if name.endswith("Warning") and name != "Warning"],
        "Warning",
    ),
    **dict.fromkeys(
        [
            "BlockingIOError",
            "ChildProcessError",
            "ConnectionError",
            "FileExistsError",
            "FileNotFoundError",
            "InterruptedError",
            "IsADirectoryError",
            "NotADirectoryError",
            "PermissionError",
            "ProcessLookupError",
            "TimeoutError",
        ],
        "OSError",
    ),
    **dict.fromkeys(
        [
            "BrokenPipeError",
            "ConnectionAbortedError",
            "ConnectionRefusedError",
            "ConnectionResetError",
        ],
        "ConnectionError",
    ),
    "UnicodeError": "ValueError",
    "IndentationError": "SyntaxError",
    "TabError": "IndentationError",
    "ModuleNotFoundError": "ImportError",
    "UnboundLocalError": "NameError",
}
_RUBY = {
    "StandardError": "Exception",
    "RuntimeError": "StandardError",
    "ArgumentError": "StandardError",
    "TypeError": "StandardError",
    "NameError": "StandardError",
    "NoMethodError": "NameError",
    "IOError": "StandardError",
    "SystemExit": "Exception",
}
_HIERARCHIES = {
    "java": (_JAVA, "Throwable"),
    "kotlin": (_JAVA, "Throwable"),
    "php": (_PHP, "throwable"),
    "python": (_PYTHON, "BaseException"),
    "ruby": (_RUBY, "Exception"),
    "c_sharp": ({}, "Exception"),
    "vb": ({}, "exception"),
    "dart": ({}, "Object"),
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


def exception_name(facts: ErrorEvidence, name: str, imports: dict[str, str] | None = None) -> str:
    """Resolve the spelling used in a throw or handler in the owner's scope."""
    if imports is None:
        imports = dict(facts.imports)
    if facts.language == "php":
        if name.startswith("\\"):
            return name[1:]
        first, sep, rest = name.partition("\\")
        alias = imports.get(first.lower())
        if alias:
            return alias + sep + rest
        return facts.namespace + "\\" + name if facts.namespace else name
    return imports.get(name, name)


def thrown_type(facts: ErrorEvidence, event: ExceptionEvent) -> str | None:
    expression = event.expression or ""
    if facts.language == "erlang":
        return erlang_callee(expression.partition("(")[0]).removeprefix("erlang:") or None
    if facts.language == "ruby":
        operand = re.match(r"(?:Kernel\.)?(?:raise|fail)(?:\s*\(\s*|\s+)(.*)", expression)
        if operand:
            value = operand[1]
            if value.startswith(("'", '"')):
                return "RuntimeError"
            constant = re.match(r"([A-Z]\w*(?:::[A-Z]\w*)*)(?:\.new\b|\s*[,)]|$)", value)
            if constant:
                return constant[1]
    return exception_name(facts, event.types[0].name) if len(event.types) == 1 else None


def _key(name: str, language: str) -> str:
    if language == "php":
        return name.replace(".", "\\").lower()
    if language == "python":
        name = name.removeprefix("builtins.")
        return "OSError" if name in {"EnvironmentError", "IOError", "WindowsError"} else name
    if language == "c_sharp":
        return name.removeprefix("System.")
    if language == "vb":
        return name.lower().removeprefix("system.")
    if language == "erlang":
        return erlang_atom(name.rstrip(":").rstrip())
    if language == "kotlin":
        name = name.removeprefix("kotlin.")
    prefix, _, simple = name.rpartition(".")
    if (
        language in {"java", "kotlin"}
        and prefix in {"java.lang", "java.io", "java.sql"}
        and simple in _JAVA.keys() | {"Throwable"}
    ):
        return simple
    return name


class Handlers:
    def __init__(self, graph: CodeGraph, language: str) -> None:
        self.graph = graph
        self.language = language
        self.bases: dict[str, set[str]] = defaultdict(set)
        self.builtins, self.root = _HIERARCHIES.get(language, ({}, None))
        self.csharp_classes: set[str] = set()
        if language == "c_sharp":
            for key, facts in graph.error_evidence.items():
                unit = graph.nodes[key]
                if facts.language != language or unit.kind != NodeKind.CLASS:
                    continue
                path = key.rsplit(":", 1)[-1]
                self.csharp_classes.add(path)
                base = dict(unit.attributes).get("csharp_exception_base")
                if base:
                    self.bases[self._type_key(path)].add(_key(str(base), language))
        for edge in graph.edges:
            if edge.kind != EdgeKind.INHERITS or edge.source_id not in graph.error_evidence:
                continue
            if graph.error_evidence[edge.source_id].language != language:
                continue
            source = edge.source_id.rsplit(":", 1)[-1]
            base = edge.target_id.rsplit(":", 1)[-1]
            if language == "java":
                base = exception_name(graph.error_evidence[edge.source_id], base)
            self.bases[self._type_key(source)].add(self._type_key(base))

    def _type_key(self, name: str) -> str:
        # System.X and X can refer to different types if the source declares X.
        if name in self.csharp_classes:
            return "global::" + name
        return _key(name, self.language)

    def _match(self, actual: str | None, expected: str) -> bool | None:
        wanted = self._type_key(expected)
        if wanted == self.root:
            return True
        if not actual:
            return None
        current = self._type_key(actual)
        if self.language == "erlang":
            return current == wanted if wanted in {"throw", "exit", "error"} else None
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
            end = next((e for e in facts.exits if e.block == clause.location), None)
            mode = end.match if end else "typed"
            names = [exception_name(facts, t.name) for t in clause.types]
            if not names and self.language == "ruby":
                names = ["StandardError"]
            if not names and self.language == "erlang":
                names = ["throw"]
            matches = [self._match(flow.error_type, name) for name in names]
            if (
                mode in {"typed", "filtered"}
                and matches
                and all(match is False for match in matches)
            ):
                continue
            known = mode == "all" or (mode == "typed" and True in matches)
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

    def _suppressed_closes(
        self, owner: str, header: SourceLocation, failure: SourceLocation
    ) -> tuple[ErrorStep, ...]:
        """After an initializer or close fails, only earlier resources can close."""
        return tuple(
            ErrorStep(
                owner,
                signal.location,
                "possible_suppressed_close",
                EdgeConfidence.UNCERTAIN,
                expression=signal.expression,
                error_type=signal.error_type,
            )
            for signal in self.graph.error_evidence[owner].signals
            if signal.action == "resource_close"
            and _contains(header, signal.location)
            and (signal.location.end_line, signal.location.end_col or 0)
            <= (failure.start_line, failure.start_col or 0)
        )

    def unwind(self, owner: str, location: SourceLocation, flow: Flow) -> Iterator[Flow]:
        """Use a stack of lazy iterators so the path limit also bounds ambiguous matches."""
        if self.language in {"sql", "fstar", "whyml"}:
            for end in self.graph.error_evidence[owner].exits:
                if end.protected_region and _contains(end.protected_region, location):
                    yield replace(
                        flow.step(owner, end.location, "possible_catch", EdgeConfidence.UNCERTAIN),
                        outcome="unknown_handler",
                    )
                    return
        groups: dict[SourceLocation, list[ExceptionEvent]] = defaultdict(list)
        exits = {e.block: e for e in self.graph.error_evidence[owner].exits}
        for event in self.graph.nodes[owner].exception_events:
            if event.kind not in {ExceptionEventKind.HANDLER, ExceptionEventKind.CLEANUP}:
                continue
            end = exits.get(event.location)
            region = event.protected_region or (end.protected_region if end else None)
            if region and (end or self.language in {"java", "php"}):
                groups[region].append(event)
        frames = []
        for region, events in groups.items():
            catches = [e for e in events if e.kind == ExceptionEventKind.HANDLER]
            header = (
                next((e for e in events if e.syntax == "resource_specification"), None)
                if self.language == "java"
                else None
            )
            cleanup = next(
                (e for e in events if e.kind == ExceptionEventKind.CLEANUP and e is not header),
                None,
            )
            if _contains(region, location) or (header and _contains(header.location, location)):
                secondary = (
                    self._suppressed_closes(owner, header.location, location) if header else ()
                )
                frames.append((region, catches, cleanup, secondary))
            elif cleanup and (
                any(_contains(e.location, location) for e in catches)
                or any(
                    (end := exits.get(e.location)) and end.body and _contains(end.body, location)
                    for e in events
                )
            ):
                frames.append((region, [], cleanup, ()))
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
            _, catches, _, secondary = frames[index]
            if not current.outcome and secondary:
                # The primary failure still selects the catch.
                current = replace(current, steps=(*current.steps, *secondary))
            stack.append(
                iter((current,)) if current.outcome else self._dispatch(owner, current, catches)
            )
