"""Locate reads of a directly delegated member without inventing call syntax."""

from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.nodes import CodeUnit, SourceLocation
from trailmark.parsers._binding_index import scope_index
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._walk import owned_syntax

_BOUNDARIES = frozenset(
    {
        "class_declaration",
        "object_declaration",
        "object_literal",
        "function_declaration",
        "lambda_literal",
        "anonymous_function",
    }
)
_SCOPES = _BOUNDARIES | {
    "class_body",
    "statements",
    "for_statement",
    "when_expression",
    "catch_block",
}
_BINDINGS = (("variable_declaration", "name"),)


@dataclass(frozen=True)
class DelegatedRead:
    owner: str
    name: str
    location: SourceLocation

    def reference(self, getter: str) -> CodeEdge:
        return CodeEdge(
            self.owner,
            getter,
            EdgeKind.REFERENCES,
            EdgeConfidence.UNCERTAIN,
            self.location,
            (("reference_context", "kotlin_delegated_read"), ("property", self.name)),
        )


def is_getter(node: Node, unit: CodeUnit) -> bool:
    attrs = dict(unit.attributes)
    modifiers = first_child_by_type(node, "modifiers")
    if (
        modifiers is None
        or not any(node_text(c) == "operator" for c in modifiers.named_children)
        or attrs.get("kotlin_visibility") in {"private", "protected"}
        or attrs.get("positional_arity") != 2
        or len(unit.parameters) != 2
        or unit.type_parameters
    ):
        return False
    owner, prop = unit.parameters
    return (
        owner.type_ref is not None
        and owner.type_ref.name in {"Any", "Any?", "kotlin.Any", "kotlin.Any?"}
        and prop.type_ref is not None
        and prop.type_ref.name in {"KProperty<*>", "kotlin.reflect.KProperty<*>"}
    )


def _read(node: Node, name: str, declaration: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "navigation_suffix":
        access = parent.parent
        return (
            access is not None
            and access.type == "navigation_expression"
            and access.parent is not None
            and access.parent.type != "call_expression"
            and first_child_by_type(parent, ".") is not None
            and any(
                c.type == "this_expression" and c.text == b"this" for c in access.named_children
            )
        )
    if parent.type in {
        "variable_declaration",
        "directly_assignable_expression",
        "callable_reference",
        "call_expression",
        "catch_block",
        "infix_expression",
        "label",
        "annotation",
    }:
        return False
    if (
        parent.type == "value_argument"
        and parent.named_child(0) == node
        and first_child_by_type(parent, "=")
    ):
        return False
    if scope_index(node, _SCOPES, _BINDINGS).declaration(node, name, True) != declaration:
        return False
    while parent is not None and parent.type != "function_declaration":
        if parent.type == "catch_block":
            identifier = first_child_by_type(parent, "simple_identifier")
            if identifier and node_text(identifier) == name:
                return False
        parent = parent.parent
    return True


def delegated_reads(
    body: Node, path: str, units: dict[SourceLocation, CodeUnit]
) -> Iterator[tuple[Node, DelegatedRead]]:
    """A member factory or a provider extension can change the delegate's type."""
    if not first_child_by_type(body, "property_declaration"):
        return
    methods = {
        method: unit
        for method in body.named_children
        if (unit := units.get(make_location(method, path)))
    }
    names = {unit.name for unit in methods.values()}
    if "provideDelegate" in names or first_child_by_type(body, "companion_object"):
        return
    properties = {}
    for declaration in body.named_children:
        delegate = first_child_by_type(declaration, "property_delegate")
        if not delegate or first_child_by_type(declaration, "receiver_type"):
            continue
        variable = first_child_by_type(declaration, "variable_declaration")
        name = first_child_by_type(variable, "simple_identifier") if variable else None
        call = first_child_by_type(delegate, "call_expression")
        receiver = call.named_child(0) if call else None
        if name and call and receiver and node_text(receiver) not in names:
            properties[node_text(name)] = (declaration, call)
    if not properties:
        return
    for method, unit in methods.items():
        if first_child_by_type(method, "receiver_type"):
            continue
        function = first_child_by_type(method, "function_body")
        if not function:
            continue
        for node in owned_syntax(
            function,
            frozenset({"simple_identifier", "interpolated_identifier"}),
            boundaries=_BOUNDARIES,
        ):
            name = node_text(node)
            prop = properties.get(name)
            if prop and _read(node, name, prop[0]):
                yield prop[1], DelegatedRead(unit.id, name, make_location(node, path))
