"""Use the same Solidity callee span for linking, source evidence and argument extraction."""

from tree_sitter import Node


def _operand(node: Node) -> Node:
    # The grammar can put earlier operators inside a member expression's
    # receiver. Never unwrap a parenthesized value or a receiver chain.
    while True:
        if node.type == "expression" and len(node.named_children) == 1:
            node = node.named_children[0]
        elif node.type == "binary_expression" and (right := node.child_by_field_name("right")):
            node = right
        elif node.type == "unary_expression" and (arg := node.child_by_field_name("argument")):
            node = arg
        elif node.type == "ternary_expression":
            arms = [c for c in node.named_children if c.type == "expression"]
            if len(arms) != 3:
                return node
            node = arms[-1]
        else:
            return node


def call_receiver(call: Node) -> Node | None:
    function = call.child_by_field_name("function")
    if function is None:
        return None
    member = _operand(function)
    receiver = member.child_by_field_name("object") if member.type == "member_expression" else None
    return _operand(receiver) if receiver is not None else None


def callee_start(node: Node) -> Node:
    """Find the actual left edge of a Solidity callee without reparsing text."""
    fields = {"member_expression": "object", "call_expression": "function", "array_access": "base"}
    node = _operand(node)
    while (field := fields.get(node.type)) is not None:
        child = node.child_by_field_name(field)
        if child is None:
            break
        node = _operand(child)
    return node
