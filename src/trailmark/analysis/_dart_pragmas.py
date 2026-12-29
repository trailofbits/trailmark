"""Resolve enabled Dart VM entry pragmas on source declarations."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from tree_sitter import Node

from trailmark.analysis._framework_attributes import api_tag
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import first_child_by_type, make_location, node_text

if TYPE_CHECKING:
    from trailmark.analysis._entrypoint_declarations import DeclarationCache
    from trailmark.models.annotations import EntrypointTag
    from trailmark.models.graph import CodeGraph
    from trailmark.models.nodes import CodeUnit


class _Unknown(Enum):
    CONDITION = "build_condition"
    EXPRESSION = "unsupported_expression"


type _Value = str | bool | None | _Unknown


def _named(node: Node) -> list[Node]:
    return [child for child in node.named_children if not child.is_extra]


def _string(node: Node) -> str | _Unknown:
    """Read adjacent plain or raw string parts between the grammar's quote tokens."""
    tokens = [child for child in node.children if not child.is_extra]
    if len(tokens) % 2 or any(token.is_named for token in tokens):
        return _Unknown.EXPRESSION  # Escapes and interpolation need evaluation.
    text = node.text or b""
    return b"".join(
        text[a.end_byte - node.start_byte : b.start_byte - node.start_byte]
        for a, b in zip(tokens[::2], tokens[1::2], strict=True)
    ).decode(errors="replace")


def _value(node: Node, constants: dict[str, _Value], depth: int = 0) -> _Value:
    if depth >= 24:
        return _Unknown.EXPRESSION
    if node.type in {"true", "false"}:
        return node.type == "true"
    if node.type == "null_literal":
        return None
    if node.type == "string_literal":
        return _string(node)
    if node.type == "identifier":
        return constants.get(node_text(node), _Unknown.EXPRESSION)
    parts = _named(node)
    if node.type in {"argument", "parenthesized_expression"} and len(parts) == 1:
        return _value(parts[0], constants, depth + 1)
    if node.type == "unary_expression" and len(parts) == 2 and parts[0].text == b"!":
        value = _value(parts[1], constants, depth + 1)
        if isinstance(value, _Unknown):
            return value
        if isinstance(value, bool):
            return not value
    # The grammar nests some mixed operators out of precedence order.
    if (
        node.type in {"logical_or_expression", "logical_and_expression"}
        and len(parts) == 3
        and not any(c.type.startswith("logical_") for c in parts[::2])
    ):
        left = _value(parts[0], constants, depth + 1)
        right = _value(parts[2], constants, depth + 1)
        if isinstance(left, bool) and isinstance(right, bool):
            return left or right if node.type == "logical_or_expression" else left and right
    if any(
        name.text in {b"fromEnvironment", b"hasEnvironment"}
        for name in syntax_nodes(node, frozenset({"identifier"}))
    ):
        return _Unknown.CONDITION
    return _Unknown.EXPRESSION


def _bindings(root: Node) -> tuple[set[str], dict[str, _Value]]:
    """Account for explicit core imports, shadowing and simple file-level constants."""
    implicit_core = True
    names = set()
    hidden = set()
    constants: dict[str, _Value] = {}
    nodes = _named(root)
    for i, node in enumerate(nodes):
        if node.type == "import_or_export":
            library = first_child_by_type(node, "library_import")
            spec = first_child_by_type(library, "import_specification") if library else None
            if spec is None:
                continue
            uri = first_child_by_type(spec, "configurable_uri")
            core = uri is not None and uri.text in {b"'dart:core'", b'"dart:core"'}
            if core:
                implicit_core = False
            alias = first_child_by_type(spec, "identifier")
            name = node_text(alias) + ".pragma" if alias else "pragma"
            visible = True
            shown = False
            for clause in spec.named_children:
                if clause.type == "combinator":
                    show = clause.children[0].type == "show"
                    includes = any(n.text == b"pragma" for n in _named(clause))
                    visible &= show == includes
                    shown |= show and includes
            if visible and core:
                names.add(name)
            elif visible and (shown or alias):
                hidden.add(name)
        elif node.type in {
            "class_definition",
            "mixin_declaration",
            "enum_declaration",
            "type_alias",
        }:
            declared = (
                first_child_by_type(node, "type_identifier")
                if node.type == "type_alias"
                else node.child_by_field_name("name")
            )
            if declared and declared.text == b"pragma":
                hidden.add("pragma")
        elif node.type == "static_final_declaration_list":
            # A simple explicit type may sit between const and the declarations.
            start = i - 2 if i and nodes[i - 1].type == "type_identifier" else i - 1
            if start < 0 or nodes[start].type != "const_builtin":
                continue
            for declaration in _named(node):
                parts = _named(declaration)
                if len(parts) == 2:
                    constants[node_text(parts[0])] = _value(parts[1], {})
                elif parts:
                    constants[node_text(parts[0])] = _value(declaration, {})
    if implicit_core:
        names.add("pragma")
    return names - hidden, constants


class DartPragmas:
    """Cache library bindings for the duration of one detection pass."""

    def __init__(self, declarations: DeclarationCache) -> None:
        self.declarations = declarations
        self.files: dict[str, tuple[set[str], dict[str, _Value]]] = {}

    def callback(self, graph: CodeGraph, unit: CodeUnit) -> EntrypointTag | None:
        node = self.declarations.declaration(unit)
        if node is None or not node.parent or node.parent.type not in {"program", "class_body"}:
            return None
        path = unit.location.file_path
        marker = node.prev_named_sibling
        while marker is not None and (marker.type == "annotation" or marker.is_extra):
            current = marker
            marker = current.prev_named_sibling
            if current.is_extra or current.has_error:
                continue
            name = current.child_by_field_name("name")
            args = first_child_by_type(current, "arguments")
            if not name or not args:
                continue
            if path not in self.files:
                root = self.declarations.syntax_root(path)
                if root is None:
                    return None
                self.files[path] = _bindings(root)
            names, values = self.files[path]
            if node_text(name) not in names:
                continue
            # A same-named class member can hide a top-level constant.
            constants = values if node.parent.type == "program" else {}
            arguments = _named(args)
            if len(arguments) not in {1, 2} or _value(arguments[0], constants) != "vm:entry-point":
                continue
            option = _value(arguments[1], constants) if len(arguments) > 1 else None
            if option is None or option is True or option in {"call", "get"}:
                return api_tag("Dart @pragma('vm:entry-point') native callback")
            if isinstance(option, _Unknown):
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        unit.id,
                        "declaration",
                        "dart.vm_entry_point",
                        make_location(current, path),
                        symbol=node_text(name),
                        arguments=(node_text(arguments[1])[:120],),
                        unresolved=(option.value, "runtime_activation"),
                    )
                )
        return None
