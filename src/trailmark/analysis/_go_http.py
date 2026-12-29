"""Lexical checks for Go HTTP registration arguments."""

from __future__ import annotations

from tree_sitter import Node

from trailmark.parsers._binding_index import ScopeIndex, syntax_nodes
from trailmark.parsers._common import node_text


def ungroup(node: Node) -> Node:
    """Discard grouping for lookup while retaining the original registration span."""
    while node.type == "parenthesized_expression" and not node.has_error:
        node = next(child for child in node.named_children if not child.is_extra)
    return node


def type_switch_alias(node: Node) -> bool:
    """A type switch binds its alias separately in each case."""
    parent = node.parent
    while parent:
        if parent.type == "type_switch_statement":
            alias = parent.child_by_field_name("alias")
            if alias and any(child.text == node.text for child in alias.named_children):
                return True
        parent = parent.parent
    return False


def package_type(scope: ScopeIndex, node: Node) -> str:
    """A local type or alias cannot use a package namesake's fields or methods."""
    name = node_text(node)
    declaration = scope.declaration(node, name, ordered=True)
    if declaration is None:
        return name
    parent = declaration.parent
    if (
        parent
        and parent.type == "type_declaration"
        and parent.parent
        and parent.parent.type == "source_file"
    ):
        return name
    return ""


def _mutations(root: Node, scope: ScopeIndex) -> set[int]:
    """Reject a write in any branch or closure, and any escape via an address."""
    writes = frozenset(
        {
            "assignment_statement",
            "short_var_declaration",
            "receive_statement",
            "range_clause",
            "unary_expression",
        }
    )
    result = set()
    for change in syntax_nodes(root, writes):
        if change.type == "unary_expression":
            op = change.child_by_field_name("operator")
            operand = change.child_by_field_name("operand")
            if not op or op.type != "&" or not operand:
                continue
            targets = [operand]
        else:
            left = change.child_by_field_name("left")
            if not left:
                continue
            targets = [child for child in left.named_children if not child.is_extra]
            if change.type == "short_var_declaration":
                # A mixed short declaration can assign to an existing name.
                if len(targets) < 2:
                    continue
            elif any(child.type == ":=" for child in change.children):
                continue
        for target in targets:
            name = ungroup(target)
            if name.type == "identifier" and (
                decl := scope.declaration(name, node_text(name), ordered=True)
            ):
                result.add(decl.id)
    return result


class HandlerAliases:
    """Follow a single initialization of a local handler, without simulating control flow."""

    def __init__(self, root: Node, scope: ScopeIndex) -> None:
        self.root = root
        self.scope = scope
        self._mutable: set[int] | None = None

    def initializer(self, declaration: Node) -> Node | None:
        if declaration.type == "short_var_declaration":
            names = declaration.child_by_field_name("left")
            if not names or names.named_child_count != 1:
                return None
            values = declaration.child_by_field_name("right")
        elif (
            declaration.type == "var_spec" and len(declaration.children_by_field_name("name")) == 1
        ):
            parent = declaration.parent
            while parent and parent.type in {"var_spec_list", "var_declaration"}:
                parent = parent.parent
            if not parent or parent.type == "source_file":
                return None
            values = declaration.child_by_field_name("value")
        else:
            return None
        if not values or values.has_error:
            return None
        expressions = [c for c in values.named_children if not c.is_extra]
        if len(expressions) != 1:
            return None
        value = ungroup(expressions[0])
        if value.type not in {"identifier", "selector_expression"}:
            return None
        if self._mutable is None:
            self._mutable = _mutations(self.root, self.scope)
        return None if declaration.id in self._mutable else value
