"""Read Julia type names independently of parameters and declared supertypes."""

from dataclasses import dataclass

from tree_sitter import Node

from trailmark.parsers._common import node_text
from trailmark.parsers._simple import first_child_type


def _parts(node: Node) -> list[Node]:
    return [child for child in node.named_children if not child.is_extra]


def _application(node: Node) -> tuple[Node, list[Node]]:
    if node.type == "parametrized_type_expression":
        parts = _parts(node)
        if len(parts) == 2 and parts[1].type == "curly_expression":
            return parts[0], _parts(parts[1])
    return node, []


def receiver_application(annotation: Node) -> tuple[str, int] | None:
    """An application of a bare local type can own a callable method."""
    name, arguments = _application(annotation)
    if arguments and name.type == "identifier":
        return node_text(name), len(arguments)
    return None


@dataclass(frozen=True)
class TypeHead:
    declaration: Node
    name: str
    parameters: tuple[str, ...] | None = ()
    base: Node | None = None

    def supertype(self) -> tuple[list[str], int] | None:
        """Recognize a module-qualified nominal base, excluding computed types."""
        if self.base is None or self.parameters is None:
            return None
        base = self.base
        while base.type == "parenthesized_expression":
            parts = _parts(base)
            if len(parts) != 1:
                return None
            base = parts[0]
        name, arguments = _application(base)
        path = []
        while name.type == "field_expression":
            parts = _parts(name)
            if len(parts) != 2 or parts[1].type != "identifier":
                return None
            path.append(node_text(parts[1]))
            name = parts[0]
        if name.type != "identifier" or node_text(name) in self.parameters:
            return None
        path.append(node_text(name))
        path.reverse()
        return path, len(arguments)


def _parameters(arguments: list[Node]) -> tuple[str, ...] | None:
    names = []
    for argument in arguments:
        if argument.type == "binary_expression":
            parts = _parts(argument)
            if len(parts) != 3 or node_text(parts[1]) not in {"<:", ">:"}:
                return None
            argument = parts[0]
        if argument.type != "identifier":
            return None
        names.append(node_text(argument))
    return tuple(names)


def type_head(node: Node) -> TypeHead | None:
    """Only a top-level <: separates a declared type from its parent."""
    name = node.child_by_field_name("name")
    if name:
        return TypeHead(node, node_text(name))
    head = first_child_type(node, {"type_head"})
    if not head or not (parts := _parts(head)):
        return None
    subject = parts[0]
    base = None
    if subject.type == "binary_expression":
        operands = _parts(subject)
        if len(operands) != 3 or node_text(operands[1]) != "<:":
            return None
        subject, _, base = operands
    name, arguments = _application(subject)
    return TypeHead(node, node_text(name), _parameters(arguments), base)
