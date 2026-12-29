"""Resolve shadowing of Go's predeclared types for parameter value transfer."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from trailmark.parsers._binding_index import scope_index, syntax_nodes
from trailmark.parsers._common import node_text

if TYPE_CHECKING:
    from tree_sitter import Node

    from trailmark.models.graph import CodeGraph


_VALUE_TYPES = frozenset(
    {
        "bool",
        "string",
        "byte",
        "rune",
        "int",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "uintptr",
    }
)


def go_value_types(node: Node) -> frozenset[str]:
    """Exclude names bound in this signature or around a function literal."""
    hidden = set()
    if node.type == "func_literal":
        index = scope_index(
            node,
            frozenset(
                {"block", "expression_case", "type_case", "communication_case", "default_case"}
            ),
            (("type_spec", "name"), ("type_alias", "name")),
        )
        hidden.update(
            name
            for name in _VALUE_TYPES & index.names
            if index.declaration(node, name, ordered=True) is not None
        )
        while (
            node.type not in {"method_declaration", "function_declaration"}
            and node.parent is not None
        ):
            node = node.parent
    if parameters := node.child_by_field_name("type_parameters"):
        hidden.update(
            node_text(name)
            for parameter in parameters.named_children
            for name in parameter.children_by_field_name("name")
        )
    if receiver := node.child_by_field_name("receiver"):
        # In a method declaration the apparent receiver type arguments declare names.
        for arguments in syntax_nodes(receiver, frozenset({"type_arguments"})):
            hidden.update(node_text(arg) for arg in arguments.named_children)
    return _VALUE_TYPES - hidden


def record_package_types(graph: CodeGraph, root: Node, path: str, package: str) -> None:
    """Package type definitions and aliases apply to the whole selected package."""
    for declaration in root.named_children:
        if declaration.type != "type_declaration":
            continue
        for spec in declaration.named_children:
            name = spec.child_by_field_name("name")
            if name is not None and (text := node_text(name)) in _VALUE_TYPES:
                graph._parse_state.go_shadowed_types.add((str(Path(path).parent), package, text))


def restrict_go_values(graph: CodeGraph) -> None:
    """Recheck after merging files because a sibling can hide a predeclared type."""
    shadows = graph._parse_state.go_shadowed_types
    if not shadows:
        return
    for ident, slots in graph.parameter_bindings.items():
        unit = graph.nodes[ident]
        directory = str(Path(unit.location.file_path).parent)
        package = dict(unit.attributes)["go_package"]
        graph.parameter_bindings[ident] = tuple(
            replace(slot, value_preserving=False)
            if slot.value_preserving
            and param.type_ref is not None
            and (directory, package, param.type_ref.name) in shadows
            else slot
            for slot, param in zip(slots, unit.parameters, strict=True)
        )
