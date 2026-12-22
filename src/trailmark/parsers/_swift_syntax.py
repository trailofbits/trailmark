"""Shared Swift syntax for exact invocation spans across grammar versions."""

from tree_sitter import Node

from trailmark.parsers._common import first_child_by_type


def _operand(node: Node) -> Node:
    """Discard surrounding operators that a grammar grouped inside a callee."""
    while True:
        if node.type == "prefix_expression":
            operator = node.child_by_field_name("operation")
            if operator is None or operator.type == ".":
                return node
            child = node.child_by_field_name("target")
        elif node.type in {"try_expression", "await_expression", "unsafe_expression"}:
            child = node.child_by_field_name("expr")
        elif node.child_by_field_name("lhs") is not None:
            child = node.child_by_field_name("rhs")
        else:
            return node
        if child is None:
            return node
        node = child


def swift_callee(call: Node) -> Node:
    return _operand(call.named_children[0]) if call.named_children else call


def generic_suffix(node: Node) -> Node | None:
    """Some Swift grammars parse a compact Type<T> as two comparisons."""
    if node.type != "comparison_expression" or node.has_error or len(node.children) != 3:
        return None
    base, left, tail = node.children
    if (
        base.type != "simple_identifier"
        or left.type != "<"
        or base.end_byte != left.start_byte
        or tail.type != "comparison_expression"
        or len(tail.children) != 3
    ):
        return None
    arg, right, suffix = tail.children
    if (
        arg.type not in {"simple_identifier", "navigation_expression"}
        or right.type != ">"
        or left.end_byte != arg.start_byte
        or arg.end_byte != right.start_byte
    ):
        return None
    return suffix


def _split_member(node: Node) -> tuple[Node, Node] | None:
    """Return the invocation and receiver end for copy.f() or Box<T>.f()."""
    if node.type == "consume_expression":
        obj = node.children[0]
        call = node.child_by_field_name("expr")
    elif (call := generic_suffix(node)) is not None:
        obj = node.children[2].children[1]
    else:
        return None
    if (
        call is not None
        and call.type == "call_expression"
        and call.start_byte == obj.end_byte
        and (call.text or b"").startswith(b".")
    ):
        return call, obj
    return None


def split_qualifier(call: Node) -> str:
    parent = call.parent
    if parent is not None and parent.type == "comparison_expression":
        parent = parent.parent
    if parent is not None and (member := _split_member(parent)) and member[0] == call:
        return (parent.text or b"")[: call.start_byte - parent.start_byte].decode(errors="replace")
    return ""


def swift_start(call: Node) -> Node:
    """Find the first token of a call, retaining chained receivers and parentheses."""
    node = call
    while True:
        if node.type == "call_expression" and node.named_children:
            callee = swift_callee(node)
            if callee.type == "simple_identifier" and callee.text == b"unsafe":
                suffix = first_child_by_type(node, "call_suffix")
                if suffix is not None and callee.end_byte < suffix.start_byte:
                    return suffix
            node = callee
        elif node.type in {"navigation_expression", "postfix_expression"}:
            target = node.child_by_field_name("target")
            if target is None:
                return node
            node = _operand(target)
        else:
            return node


def swift_arguments_owner(call: Node) -> Node:
    """A trailing closure can be parsed as a second call wrapping the argument list."""
    if member := _split_member(call):
        call = member[0]
    if call.type == "call_expression" and call.named_children:
        inner = swift_callee(call)
        if inner.type in {"call_expression", "constructor_expression"}:
            suffix = first_child_by_type(call, "call_suffix")
            if (
                suffix is not None
                and first_child_by_type(suffix, "value_arguments") is None
                and first_child_by_type(suffix, "lambda_literal") is not None
            ):
                return inner
    return call


def swift_full_call(call: Node) -> Node:
    """Keep a split trailing closure in its invocation without adding a second edge."""
    parent = call.parent
    while parent is not None and parent.type in {
        "try_expression",
        "await_expression",
        "unsafe_expression",
    }:
        parent = parent.parent
    if (
        parent is not None
        and parent.type == "comparison_expression"
        and parent.parent is not None
        and _split_member(parent.parent)
    ):
        parent = parent.parent
    if parent is not None and swift_arguments_owner(parent) == call:
        return parent
    return call


def swift_receiver(call: Node) -> Node | None:
    if member := _split_member(call):
        return member[1]
    if call.type != "call_expression":
        return None
    callee = swift_callee(swift_arguments_owner(call))
    if callee.type == "navigation_expression":
        return callee.child_by_field_name("target")
    return None


def trailing_closures(call: Node) -> list[tuple[Node, str | None]]:
    """Collect the first trailing closure and the labels on subsequent closures."""
    closures = []
    if (suffix := generic_suffix(call)) is not None and suffix.type == "lambda_literal":
        return [(suffix, None)]
    if member := _split_member(call):
        call = member[0]
    for suffix in call.named_children:
        if suffix.type not in {"call_suffix", "constructor_suffix"}:
            continue
        name = None
        for child in suffix.named_children:
            if child.type == "simple_identifier":
                name = (child.text or b"").decode(errors="replace")
            elif child.type == "lambda_literal":
                closures.append((child, name))
                name = None
    return closures
