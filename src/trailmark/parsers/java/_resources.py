"""Retain Java resource-close candidates separately from written invocations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.error_trace import ErrorSignal
from trailmark.models.exceptions import ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._jvm import QualifiedCalls, explicit_imports, java_bases

_CLOSEABLE = {"AutoCloseable", "java.lang.AutoCloseable", "Closeable", "java.io.Closeable"}
_COMMENTS = {"line_comment", "block_comment"}
_TYPES = frozenset(
    {"class_declaration", "interface_declaration", "record_declaration", "enum_declaration"}
)


@dataclass(frozen=True)
class _Resource:
    location: SourceLocation
    name: str
    type_key: str | SourceLocation | None


@dataclass(frozen=True)
class _Close:
    target: str
    empty: bool
    thrown: str | None


def _children(block: Node) -> list[Node]:
    return [n for n in block.named_children if n.type not in _COMMENTS]


def _close(
    declaration: Node, methods: dict[SourceLocation, CodeUnit], path: str, graph: CodeGraph
) -> _Close | None:
    if not any(
        kind == EdgeKind.IMPLEMENTS and base in _CLOSEABLE for kind, base in java_bases(declaration)
    ):
        return None
    body = declaration.child_by_field_name("body")
    if not body:
        return None
    candidates = []
    for node in body.named_children:
        method = methods.get(make_location(node, path))
        parameters = node.child_by_field_name("parameters")
        if not method or not parameters or _children(parameters):
            continue
        modifiers = first_child_by_type(node, "modifiers")
        if (
            not modifiers
            or not first_child_by_type(modifiers, "public")
            or first_child_by_type(modifiers, "static")
            or not first_child_by_type(node, "void_type")
        ):
            continue
        block = node.child_by_field_name("body")
        statements = _children(block) if block else []
        thrown = None
        if len(statements) == 1 and statements[0].type == "throw_statement":
            for event in method.exception_events:
                if event.kind == ExceptionEventKind.RAISE and len(event.types) == 1:
                    raw = event.types[0].name
                    thrown = dict(graph.error_evidence[method.id].imports).get(raw, raw)
        candidates.append(_Close(method.id, bool(block) and not statements, thrown))
    return candidates[0] if len(candidates) == 1 else None


def _resource(
    node: Node,
    path: str,
    package: str,
    imports: dict[str, str | None],
    nested: dict[str, list[Node]],
) -> _Resource | None:
    value = node.child_by_field_name("value")
    if value and value.type == "null_literal":
        return None
    name = node.child_by_field_name("name") or node
    target: str | SourceLocation | None = None
    if (
        value
        and value.type == "object_creation_expression"
        and not first_child_by_type(value, "class_body")
    ):
        typ = value.child_by_field_name("type")
        if typ and typ.type in {"type_identifier", "scoped_type_identifier"}:
            raw = node_text(typ)
            visible = [
                decl
                for decl in nested.get(raw, ())
                if decl.parent and decl.parent.start_byte <= node.start_byte < decl.parent.end_byte
            ]
            if len(visible) == 1:
                target = make_location(visible[0], path)
            elif "." in raw:
                target = raw
            elif not visible:
                target = imports.get(raw, f"{package}.{raw}".lstrip("."))
    return _Resource(make_location(node, path), node_text(name), target)


class JavaCalls(QualifiedCalls):
    """Bind direct constructions after collecting classes across selected files."""

    def __init__(self) -> None:
        super().__init__()
        self._types: dict[str | SourceLocation, list[_Close | None]] = defaultdict(list)
        self._groups: list[tuple[str, list[_Resource], bool]] = []

    def collect(self, graph: CodeGraph, root: Node, package: str) -> None:
        super().collect(graph, root, package)
        if root.has_error:
            return
        path = graph.root_path
        methods = {
            unit.location: unit
            for unit in graph.nodes.values()
            if unit.kind == NodeKind.METHOD and unit.name == "close"
        }
        for declaration in root.named_children:
            if declaration.type != "class_declaration":
                continue
            name = declaration.child_by_field_name("name")
            if name:
                key = f"{package}.{node_text(name)}".lstrip(".")
                self._types[key].append(_close(declaration, methods, path, graph))
        owners = {
            e.location: unit.id
            for unit in graph.nodes.values()
            for e in unit.exception_events
            if e.syntax == "resource_specification"
        }
        if not owners:
            return
        imports = explicit_imports(root)
        # Member classes take precedence within their lexical scope. Local or
        # competing declarations block fallback to a same-named package type.
        nested: dict[str, list[Node]] = defaultdict(list)
        for declaration in syntax_nodes(root, _TYPES):
            name = declaration.child_by_field_name("name")
            parent = declaration.parent
            if not name or not parent or parent == root:
                continue
            nested[node_text(name)].append(declaration)
            if parent.type == "class_body" and declaration.type == "class_declaration":
                self._types[make_location(declaration, path)].append(
                    _close(declaration, methods, path, graph)
                )
        for header in syntax_nodes(root, frozenset({"resource_specification"})):
            owner = owners.get(make_location(header, path))
            body = header.parent.child_by_field_name("body") if header.parent else None
            if owner and body:
                resources = [
                    item
                    for node in reversed(header.named_children)
                    if node.type == "resource"
                    and (item := _resource(node, path, package, imports, nested))
                ]
                statements = _children(body)
                thrown = len(statements) == 1 and statements[0].type == "throw_statement"
                self._groups.append((owner, resources, thrown))

    def link(self, graph: CodeGraph) -> None:
        super().link(graph)
        for owner, resources, primary in self._groups:
            facts = graph.error_evidence[owner]
            signals = list(facts.signals)
            gaps = set(facts.gaps)
            for order, resource in enumerate(resources):
                candidates = self._types.get(resource.type_key or "", ())
                close = candidates[0] if len(candidates) == 1 else None
                if close:
                    graph.edges.append(
                        CodeEdge(
                            owner,
                            close.target,
                            EdgeKind.REFERENCES,
                            EdgeConfidence.UNCERTAIN,
                            resource.location,
                            (
                                ("reference_context", "java_resource_close"),
                                ("resource", resource.name),
                                ("close_order", order),
                            ),
                        )
                    )
                    if close.empty:
                        continue
                if close and close.thrown:
                    outcome = "suppressed" if primary else None
                    primary = True
                else:
                    outcome = (
                        "unknown_resource_close_effect"
                        if close
                        else "unknown_resource_close_target"
                    )
                    gaps.add(outcome)
                signals.append(
                    ErrorSignal(
                        resource.location,
                        "resource_close",
                        resource.name,
                        outcome,
                        EdgeConfidence.UNCERTAIN,
                        close.thrown if close else None,
                    )
                )
            graph.error_evidence[owner] = replace(
                facts, signals=tuple(signals), gaps=tuple(sorted(gaps))
            )
