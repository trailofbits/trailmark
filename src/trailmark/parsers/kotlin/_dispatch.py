"""Resolve direct Kotlin constructions after collecting the inspected package."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace

from tree_sitter import Node

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._jvm import QualifiedCalls, _extra_bindings, _shadowed, explicit_imports
from trailmark.parsers.kotlin._delegates import DelegatedRead, delegated_reads, is_getter
from trailmark.parsers.kotlin._overloads import argument_count

_COMMENTS = {"line_comment", "multiline_comment"}
_DECLARATIONS = {"class_declaration", "object_declaration", "type_alias"}
_LITERALS = {
    "string_literal": "String",
    "character_literal": "Char",
    "boolean_literal": "Boolean",
}
_BUILTINS = {"Int", *_LITERALS.values(), "Any", "KProperty"}


def _name(node: Node, kind: str = "simple_identifier") -> str:
    name = first_child_by_type(node, kind)
    return node_text(name) if name is not None else ""


def _arguments(node: Node) -> tuple[str, ...] | None:
    """Only simple literal types establish applicability against an extension."""
    suffix = first_child_by_type(node, "call_suffix")
    if (
        suffix is None
        or first_child_by_type(suffix, "type_arguments")
        or argument_count(node) is None
    ):
        return None
    arguments = first_child_by_type(suffix, "value_arguments")
    if arguments is None:
        return None
    types = []
    for arg in arguments.named_children:
        if arg.type in _COMMENTS:
            continue
        values = [child for child in arg.named_children if child.type not in _COMMENTS]
        if len(values) != 1:
            return None
        value = values[0]
        typ = _LITERALS.get(value.type)
        if value.type == "integer_literal":
            text = node_text(value)
            if text.isdecimal() and len(text) <= 10 and int(text) <= 2**31 - 1:
                typ = "Int"
        if not typ:
            return None
        types.append(typ)
    return tuple(types)


def _constructor(node: Node, body: Node) -> tuple[str, ...] | None:
    """A concrete class with a single accessible, fixed primary constructor."""
    if (
        node.type != "class_declaration"
        or first_child_by_type(node, "class") is None
        or first_child_by_type(node, "type_parameters")
        or first_child_by_type(node, "delegation_specifier")
        or first_child_by_type(body, "secondary_constructor")
        or first_child_by_type(body, "companion_object")
    ):
        return None
    primary = first_child_by_type(node, "primary_constructor")
    for site in (node, primary):
        modifiers = first_child_by_type(site, "modifiers") if site else None
        if modifiers and any(
            node_text(c) not in {"public", "internal", "final", "open"}
            for c in modifiers.named_children
        ):
            return None
    types = []
    for parameter in primary.named_children if primary else ():
        if parameter.type in {"modifiers", *_COMMENTS}:
            continue
        if (
            parameter.type != "class_parameter"
            or first_child_by_type(parameter, "=")
            or first_child_by_type(parameter, "modifiers")
        ):
            return None
        types.append(_name(parameter, "user_type").removeprefix("kotlin."))
    return tuple(types)


@dataclass
class _Class:
    parameters: tuple[str, ...]
    local_types: set[str]
    methods: dict[str, list[CodeUnit]] = field(default_factory=lambda: defaultdict(list))
    getter: str | None = None

    def member(self, name: str, arguments: tuple[str, ...]) -> str | None:
        family = self.methods.get(name, ())
        arities = {m.id: dict(m.attributes).get("positional_arity") for m in family}
        matches = [m for m in family if arities[m.id] == len(arguments)]
        if None in arities.values() or len(matches) != 1:
            return None
        target = matches[0]
        if target.type_parameters or dict(target.attributes).get("kotlin_visibility") in {
            "private",
            "protected",
        }:
            return None
        parameters = tuple(
            p.type_ref.name.removeprefix("kotlin.") if p.type_ref else "" for p in target.parameters
        )
        return target.id if parameters == arguments else None


@dataclass(frozen=True)
class _Construction:
    name: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class _MemberCall:
    receiver: _Construction
    location: SourceLocation
    name: str
    arguments: tuple[str, ...]


def _qualified(package: str, name: str) -> str:
    return f"{package}.{name}" if package else name


class KotlinCalls(QualifiedCalls):
    """Keep source facts until all potential classes and factories are known."""

    def __init__(self) -> None:
        super().__init__()
        self._classes: dict[str, _Class] = {}
        self._blocked: set[str] = set()
        self._sites: dict[SourceLocation, _MemberCall] = {}
        self._reads: list[tuple[DelegatedRead, _Construction]] = []

    def collect(self, graph: CodeGraph, root: Node, package: str) -> None:
        super().collect(graph, root, package)
        if root.has_error:
            return
        path = graph.root_path
        wildcards: set[str] = set()
        imports = explicit_imports(root, wildcards=wildcards)
        imported = {
            name
            for name, target in imports.items()
            if name in _BUILTINS
            and target != f"kotlin.{name}"
            and (name, target) != ("KProperty", "kotlin.reflect.KProperty")
        }
        if wildcards:
            imported.update(_BUILTINS)
        extra = None
        units = {u.location: u for u in graph.nodes.values() if u.kind == NodeKind.METHOD}

        def construction(call: Node) -> _Construction | None:
            nonlocal extra
            receiver = call.named_child(0)
            if receiver is None or receiver.type != "simple_identifier":
                return None
            if extra is None:
                extra = _extra_bindings(root, path, self.members)
            name = node_text(receiver)
            qualified = imports.get(name, _qualified(package, name))
            if not qualified or _shadowed(receiver, name, extra):
                return None
            ancestor = call.parent
            while ancestor is not None:
                if ancestor.type in {"lambda_literal", "object_literal", "anonymous_function"}:
                    return None
                if ancestor.type in {"function_declaration", "class_declaration"} and (
                    first_child_by_type(ancestor, "receiver_type")
                    or first_child_by_type(ancestor, "delegation_specifier")
                ):
                    return None
                ancestor = ancestor.parent
            args = _arguments(call)
            return _Construction(qualified, args) if args is not None else None

        for declaration in root.named_children:
            self._declaration(declaration, package, path, units, imported)
            body = first_child_by_type(declaration, "class_body")
            if body is not None and "provideDelegate" not in imports and not wildcards:
                for call, read in delegated_reads(body, path, units):
                    if candidate := construction(call):
                        self._reads.append((read, candidate))

        for call in syntax_nodes(root, frozenset({"call_expression"})):
            navigation = call.named_child(0)
            if navigation is None or navigation.type != "navigation_expression":
                continue
            receiver = navigation.named_child(0)
            suffix = first_child_by_type(navigation, "navigation_suffix")
            if receiver is None or receiver.type != "call_expression" or suffix is None:
                continue
            if first_child_by_type(suffix, ".") is None:
                continue
            candidate = construction(receiver)
            arguments = _arguments(call)
            if candidate and arguments is not None:
                self._sites[make_location(call, path)] = _MemberCall(
                    candidate, make_location(receiver, path), _name(suffix), arguments
                )

    def _declaration(
        self,
        node: Node,
        package: str,
        path: str,
        units: dict[SourceLocation, CodeUnit],
        imported: set[str],
    ) -> None:
        if node.type == "function_declaration":
            self._blocked.add(_qualified(package, _name(node)))
            return
        if node.type == "property_declaration":
            variable = first_child_by_type(node, "variable_declaration")
            if variable:
                self._blocked.add(_qualified(package, _name(variable)))
            return
        if node.type not in _DECLARATIONS:
            return
        name = _qualified(package, _name(node, "type_identifier"))
        body = first_child_by_type(node, "class_body")
        parameters = _constructor(node, body) if body else None
        if body is None or parameters is None or name in self._classes:
            self._blocked.add(name)
            return
        info = self._classes[name] = _Class(parameters, imported.copy())
        for member in body.named_children:
            if member.type in _DECLARATIONS:
                info.local_types.add(_name(member, "type_identifier"))
            unit = units.get(make_location(member, path))
            if unit:
                info.methods[unit.name].append(unit)
                if unit.name == "getValue" and is_getter(member, unit):
                    info.getter = unit.id

    def _target(self, construction: _Construction, types: tuple[str, ...]) -> _Class | None:
        info = self._classes.get(construction.name)
        if (
            construction.name in self._blocked
            or not info
            or info.parameters != construction.arguments
        ):
            return None
        # An unqualified type such as String need not denote the built-in.
        package = construction.name.rpartition(".")[0]
        for typ in (*construction.arguments, *types):
            key = _qualified(package, typ)
            if typ in info.local_types or key in self._classes or key in self._blocked:
                return None
        return info

    def link(self, graph: CodeGraph) -> None:
        super().link(graph)
        if self._sites:
            edges = {edge.location: edge for edge in graph.edges if edge.kind == EdgeKind.CALLS}
            for index, edge in enumerate(graph.edges):
                site = self._sites.get(edge.location) if edge.location is not None else None
                if (
                    not site
                    or edge.kind != EdgeKind.CALLS
                    or edge.confidence != EdgeConfidence.INFERRED
                    or edge.target_id in graph.nodes
                ):
                    continue
                inner = edges.get(site.location)
                if (
                    not inner
                    or inner.confidence != EdgeConfidence.CERTAIN
                    or inner.target_id in graph.nodes
                    or dict(inner.attributes).get("binding_blocked")
                ):
                    continue
                info = self._target(site.receiver, site.arguments)
                if info and (target := info.member(site.name, site.arguments)):
                    graph.edges[index] = replace(edge, target_id=target)
        for read, construction in self._reads:
            info = self._target(construction, ("Any", "KProperty"))
            if not info or not info.getter or len(info.methods["getValue"]) != 1:
                continue
            package = self.packages[read.location.file_path]
            if (
                "provideDelegate" in info.methods
                or _qualified(package, "provideDelegate") in self._blocked
            ):
                continue
            graph.edges.append(read.reference(info.getter))
