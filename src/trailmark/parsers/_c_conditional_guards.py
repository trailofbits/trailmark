"""Physical source guards for C-family declarations and relationships."""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from tree_sitter import Node

from trailmark.analysis.proxies import unit_type_refs
from trailmark.models._replace import replace
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._c_conditional_profiles import CONDITIONAL, condition
from trailmark.parsers._common import first_child_by_type, node_text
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


_OBJC_TYPES = frozenset({"class_interface", "class_implementation", "protocol_declaration"})
_TYPES = _OBJC_TYPES | {"struct_specifier", "class_specifier", "enum_specifier"}


class _Conditions:
    """Index physical arms by directive line, independent of grammar wrappers."""

    def __init__(self, root: Node, source: bytes) -> None:
        self.directives = list(_directives(root, source)) if _OPEN.search(source) else []
        self.starts = [0]
        self.arms = [0]
        self.parents: dict[int, int] = {}
        self.suffixes: dict[int, str] = {}
        self.targets: dict[str, dict[int, str]] = {}
        for start, _, kind, _ in self.directives:
            if start <= self.starts[-1]:
                continue
            current = self.arms[-1]
            if kind in {b"if", b"ifdef", b"ifndef"}:
                self.parents[start] = current
            elif not current:
                continue
            elif kind != b"endif":
                self.parents[start] = self.parents[current]
            self.starts.append(start)
            self.arms.append(self.parents[current] if kind == b"endif" else start)

    def arm(self, line: int) -> int:
        return self.arms[bisect_right(self.starts, line) - 1]

    def target(self, base: str, line: int) -> str | None:
        if variants := self.targets.get(base):
            for arm in enclosing_arms(line):
                if arm in variants:
                    return variants[arm]
        return None


_CONDITIONS: ContextVar[_Conditions | None] = ContextVar("_CONDITIONS", default=None)


def enclosing_arms(line: int) -> Iterator[int]:
    """Yield innermost arm first. Identical text in separate groups has distinct IDs."""
    if state := _CONDITIONS.get():
        arm = state.arm(line)
        while arm:
            yield arm
            arm = state.parents[arm]


def _type_name(node: Node) -> tuple[str, str] | None:
    if node.type in _OBJC_TYPES:
        name = first_child_by_type(node, "identifier")
        if name is None or first_child_by_type(node, "("):
            return None
        return ("protocol" if node.type == "protocol_declaration" else "class", node_text(name))
    name = node.child_by_field_name("name")
    if name is None or node.child_by_field_name("body") is None:
        return None
    return "type", node_text(name)


def _lexical_owner(node: Node) -> tuple[int, str]:
    """Reopened C++ namespaces share a scope. Nested types and functions do not."""
    names = []
    owner = node.parent
    while owner:
        if owner.type == "namespace_definition":
            name = owner.child_by_field_name("name")
            names.append(node_text(name) if name else "$anonymous")
        elif owner.type in _TYPES or owner.type in {"function_definition", "compound_statement"}:
            break
        owner = owner.parent
    return (owner.id if owner else 0, "::".join(reversed(names)))


@contextmanager
def conditional_types(root: Node, source: bytes) -> Generator[None]:
    """Find competing definitions before recording their members and base edges."""
    state = _Conditions(root, source)
    groups: dict[tuple[tuple[int, str], str, str], dict[int, list[Node]]] = {}
    if state.directives:
        for node in syntax_nodes(root, _TYPES):
            if (arm := state.arm(node.start_point.row + 1)) and (key := _type_name(node)):
                # An Objective-C interface and its implementation in one arm
                # describe the same class. The other arm has a different owner.
                arms = groups.setdefault((_lexical_owner(node), *key), {})
                arms.setdefault(arm, []).append(node)
    for arms in groups.values():
        if len(arms) > 1:
            for nodes in arms.values():
                line, column = nodes[0].start_point
                for node in nodes:
                    state.suffixes[node.id] = f"@{line + 1}_{column}"
    token = _CONDITIONS.set(state)
    try:
        yield
    finally:
        _CONDITIONS.reset(token)


def conditional_type_id(node: Node, base: str) -> str:
    state = _CONDITIONS.get()
    if state is None:
        return base
    line = node.start_point.row + 1
    if suffix := state.suffixes.get(node.id):
        target = base + suffix
        state.targets.setdefault(base, {})[state.arm(line)] = target
        return target
    if base in state.targets and node.type in _OBJC_TYPES and first_child_by_type(node, "("):
        return state.target(base, line) or base
    return base


def conditional_target(graph: CodeGraph, owner: str, name: str, line: int) -> str | None:
    """Search enclosing lexical scopes, and inside each, the visible physical arms."""
    state = _CONDITIONS.get()
    if state and state.targets:
        module, _, path = owner.partition(":")
        enclosing = path.split(".")[:-1]
        for depth in range(len(enclosing), -1, -1):
            base = f"{module}:{'.'.join([*enclosing[:depth], name])}"
            if target := state.target(base, line):
                return target
            if base in graph.nodes:
                break
    return None


def conditional_children(parent: Node) -> Iterator[Node]:
    """Visit members of each alternative without descending into declarations."""
    pending = list(reversed(parent.named_children))
    while pending:
        node = pending.pop()
        if node.type in _DIRECTIVES and node.type != "preproc_call":
            pending.extend(reversed(node.named_children))
        else:
            yield node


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
    state = _CONDITIONS.get()
    for start, end, kind, test in state.directives if state else _directives(root, source):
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


def _relationship_line(edge: CodeEdge, declarations: dict[str, int]) -> int | None:
    if edge.kind == EdgeKind.CONTAINS:
        return declarations.get(edge.target_id)
    if edge.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS, EdgeKind.TYPE_USES}:
        return edge.location.start_line if edge.location else declarations.get(edge.source_id)
    if edge.kind in _LOCATED and edge.location is not None:
        return edge.location.start_line
    return None


def collect_guarded_evidence(
    root: Node,
    path: str,
    graph: CodeGraph,
    *,
    source: bytes,
    pending_bases: list[CodeEdge] | None = None,
) -> None:
    """Attach lexical guards before the shared collector builds call sites."""
    if not _OPEN.search(source):
        collect_source_evidence(root, path, graph, source=source)
        return
    declarations = {
        key: unit.location.start_line
        for key, unit in graph.nodes.items()
        if unit.kind != NodeKind.MODULE and unit.location.file_path == path
    }
    locations = {
        index: line
        for index, edge in enumerate(graph.edges)
        if (line := _relationship_line(edge, declarations)) is not None
    }
    lines = set(locations.values()) | set(declarations.values())
    if pending_bases:
        lines.update(e.location.start_line for e in pending_bases if e.location)
    guards, directives = _guards(root, source, lines)
    state = _CONDITIONS.get()
    if state and state.targets:
        for key, line in declarations.items():
            if line not in guards:
                continue
            for ref in unit_type_refs(graph.nodes[key]):
                if not ref.module and (target := conditional_target(graph, key, ref.name, line)):
                    graph._parse_state.conditional_type_targets[key, ref.name] = target
    if pending_bases:
        for i, edge in enumerate(pending_bases):
            if edge.location and (raw := guards.get(edge.location.start_line)):
                pending_bases[i] = replace(
                    edge, attributes=(*edge.attributes, ("conditional_guards", raw))
                )
    for key, line in declarations.items():
        unit = graph.nodes[key]
        if line in guards and ("conditional_guards", guards[line]) not in unit.attributes:
            graph.nodes[key] = replace(
                unit, attributes=(*unit.attributes, ("conditional_guards", guards[line]))
            )
    for index, line in locations.items():
        if line in guards:
            edge = graph.edges[index]
            graph.edges[index] = replace(
                edge, attributes=(*edge.attributes, ("conditional_guards", guards[line]))
            )
    if directives:
        graph.edges[:] = [
            edge
            for i, edge in enumerate(graph.edges)
            if edge.kind not in _LOCATED or locations.get(i) not in directives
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
