"""Evaluate attributed and conventional actions on inspected C# controllers."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace

from tree_sitter import Node

from trailmark.analysis._entrypoint_declarations import DeclarationCache, _owned_attributes
from trailmark.analysis._framework_attributes import (
    _CONTROLLERS,
    _FUNCTIONS,
    _HTTP,
    _dotnet_names,
    _modifiers,
    api_tag,
)
from trailmark.models.annotations import EntrypointTag
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import first_child_by_type, node_text


@dataclass(frozen=True)
class _Method:
    key: str
    modifiers: set[str]
    attributes: set[str]
    signature: tuple[str, tuple[str, ...]]


def _method(key: str, node: Node, cache: DeclarationCache, conventional: bool) -> _Method | None:
    modifiers = _modifiers(node)
    if (
        node.type != "method_declaration"
        or modifiers & {"private", "protected", "internal", "static"}
        or first_child_by_type(node, "type_parameter_list")
    ):
        return None
    attributes = _dotnet_names(cache, node, _owned_attributes(node), vb=False)
    if (
        not conventional
        and not attributes & (_HTTP | {"NonAction"})
        and "override" not in modifiers
    ):
        return None
    name = node.child_by_field_name("name")
    parameters = node.child_by_field_name("parameters")
    if not name or not parameters:
        return None
    # An override may rename parameters. Compare written types and passing modes.
    types = tuple(
        node_text(c)
        for p in parameters.named_children
        for c in p.children
        if c == p.child_by_field_name("type") or c.type == "modifier"
    )
    # A params array is written directly on the parameter list in this grammar.
    if array := parameters.child_by_field_name("type"):
        types = (*types, node_text(array))
    return _Method(key, modifiers, attributes, (node_text(name), types))


def _effective_methods(lineage: list[str], methods: dict[str, list[_Method]]) -> dict[str, _Method]:
    """Move inherited HTTP and NonAction markers only onto a written override."""
    selected: dict[str, _Method] = {}
    virtual: dict[tuple[str, tuple[str, ...]], str] = {}
    for owner in reversed(lineage):
        for method in methods.get(owner, ()):
            if "override" in method.modifiers and (parent := virtual.get(method.signature)):
                previous = selected.pop(parent)
                method = replace(method, attributes=method.attributes | previous.attributes)
            if method.modifiers & {"abstract", "override", "virtual"}:
                virtual[method.signature] = method.key
            selected[method.key] = method
    return selected


def mvc_actions(
    graph: CodeGraph, cache: DeclarationCache, classes: dict[str, Node], conventions: set[str]
) -> dict[str, EntrypointTag]:
    """Keep a declaration once even if several concrete controllers expose it."""
    methods: dict[str, list[_Method]] = defaultdict(list)
    bases: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        if edge.source_id not in classes:
            continue
        if edge.kind == EdgeKind.INHERITS and edge.target_id in classes:
            bases[edge.source_id].add(edge.target_id)
        if edge.kind == EdgeKind.CONTAINS:
            unit = graph.nodes[edge.target_id]
            if (
                unit.kind == NodeKind.METHOD
                and (method := cache.declaration(unit))
                and (candidate := _method(unit.id, method, cache, unit.id in conventions))
            ):
                methods[edge.source_id].append(candidate)

    if not methods:
        return {}
    markers = {
        key: _dotnet_names(cache, node, _owned_attributes(node), vb=False)
        for key, node in classes.items()
    }
    result: dict[str, EntrypointTag] = {}
    for key, node in classes.items():
        modifiers = _modifiers(node)
        parent = node.parent
        if parent and parent.type == "declaration_list":
            parent = parent.parent
        if (
            not parent
            or parent.type not in {"namespace_declaration", "compilation_unit"}
            or modifiers & {"abstract", "internal", "static", "file"}
            or graph.nodes[key].type_parameters
        ):
            continue
        lineage = [key]
        seen = {key}
        while len(parents := bases.get(lineage[-1], ())) == 1:
            base = next(iter(parents))
            if base in seen or graph.nodes[base].type_parameters:
                break
            seen.add(base)
            lineage.append(base)
        if any("NonController" in markers[owner] for owner in lineage):
            continue
        controller = graph.nodes[key].name.casefold().endswith("controller") or any(
            markers[owner] & _CONTROLLERS for owner in lineage
        )
        if controller and not modifiers & {"public", "partial"}:
            continue
        # Retain standalone HTTP-attribute snippets with omitted visibility.
        if not controller:
            lineage = [key]
        for method in _effective_methods(lineage, methods).values():
            if (
                "abstract" in method.modifiers
                or (controller and "public" not in method.modifiers)
                or "NonAction" in method.attributes
                or method.attributes & _FUNCTIONS
            ):
                continue
            if method.attributes & _HTTP:
                result[method.key] = api_tag("ASP.NET Core HTTP handler")
            elif method.key in conventions and "public" in modifiers:
                result[method.key] = api_tag("ASP.NET Core MVC action (convention)")
    return result
