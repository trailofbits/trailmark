"""Physical source guards for C-family calls, independent of profile recovery."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

from tree_sitter import Node

from trailmark.models._replace import replace
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._c_conditional_profiles import CONDITIONAL, condition
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._exceptions import with_exception_events

_OPEN = re.compile(rb"#\s*(?:if|i?\\)")
_DIRECTIVES = frozenset(
    {
        "preproc_if",
        "preproc_ifdef",
        "preproc_elif",
        "preproc_elifdef",
        "preproc_else",
        "preproc_call",
    }
)
_LOCATED = frozenset({EdgeKind.CALLS, EdgeKind.REFERENCES})
type _Test = tuple[str, bool]


def _directives(root: Node, source: bytes) -> Iterator[tuple[int, int, bytes, _Test | None]]:
    """Read directive lines from syntax, ignoring lookalikes in literals and comments."""
    from trailmark.parsers.c._recovery import _directive_text

    skip_until = 0
    for node in syntax_nodes(root, _DIRECTIVES, tokens=frozenset({"#endif"})):
        if node.start_byte < skip_until:
            continue
        if node.type in {"preproc_if", "preproc_ifdef"} and node.has_error:
            # Leave incomplete groups to the existing bounded profile recovery.
            skip_until = node.end_byte
            continue
        line = node.start_point.row + 1
        if node.type in {"#endif", "preproc_else"}:
            yield line, line, b"endif" if node.type == "#endif" else b"else", None
            continue
        if node.type == "preproc_call":
            # A spliced keyword or Objective-C #elifdef can be a generic directive.
            text = _directive_text(source[node.start_byte : node.end_byte])
            end = node.end_point.row  # Includes the trailing newline.
        else:
            operand = node.child_by_field_name("condition") or node.child_by_field_name("name")
            if operand is None:
                continue
            text = _directive_text(source[node.start_byte : operand.end_byte])
            end = operand.end_point.row + 1
        if match := CONDITIONAL.match(text):
            kind = match[1]
            test = None if kind in {b"else", b"endif"} else condition(text, kind)
            yield line, end, kind, test


def _guards(root: Node, source: bytes, lines: set[int]) -> tuple[dict[int, str], set[int]]:
    """Sweep source lines once. Each #elif adds a failed test before its own test."""
    pending = sorted(lines, reverse=True)
    guards: dict[int, str] = {}
    directives: set[int] = set()
    tests: list[_Test] = []
    groups: list[int] = []
    for start, end, kind, test in _directives(root, source):
        if not pending:
            break
        encoded = None
        while pending and pending[-1] < start:
            line = pending.pop()
            if tests:
                if encoded is None:
                    encoded = json.dumps(
                        [{"expression": expression, "value": value} for expression, value in tests]
                    )
                guards[line] = encoded
        while pending and pending[-1] <= end:
            directives.add(pending.pop())
        if kind in {b"if", b"ifdef", b"ifndef"}:
            groups.append(len(tests))
        elif not groups:
            continue
        elif kind == b"endif":
            del tests[groups.pop() :]
            continue
        else:
            expression, value = tests[-1]
            tests[-1] = expression, not value
        if test is not None:
            tests.append(test)
    return guards, directives


def collect_guarded_evidence(root: Node, path: str, graph: CodeGraph, *, source: bytes) -> None:
    """Attach lexical guards before the shared collector builds call sites."""
    if not _OPEN.search(source):
        collect_source_evidence(root, path, graph, source=source)
        return
    locations = {
        index: edge.location.start_line
        for index, edge in enumerate(graph.edges)
        if edge.kind in _LOCATED and edge.location is not None
    }
    guards, directives = _guards(root, source, set(locations.values()))
    for index, line in locations.items():
        if line in guards:
            edge = graph.edges[index]
            graph.edges[index] = replace(
                edge, attributes=(*edge.attributes, ("conditional_guards", guards[line]))
            )
    if directives:
        graph.edges[:] = [
            edge for i, edge in enumerate(graph.edges) if locations.get(i) not in directives
        ]
    collect_source_evidence(root, path, graph, source=source)
    if directives:
        # Status and termination evidence is collected from syntax independently.
        for key, facts in graph.error_evidence.items():
            uses = tuple(use for use in facts.uses if use.call.start_line not in directives)
            if uses != facts.uses:
                graph.error_evidence[key] = replace(facts, uses=uses)
            unit = graph.nodes[key]
            events = [e for e in unit.exception_events if e.location.start_line not in directives]
            if len(events) != len(unit.exception_events):
                graph.nodes[key] = with_exception_events(unit, events, graph.language)
