"""Literal Ruby visibility modifiers shared by extraction and call binding."""

from tree_sitter import Node

from trailmark.parsers._common import node_text

VISIBILITIES = frozenset({"private", "protected", "public"})
CLASS_VISIBILITIES = frozenset({"private_class_method", "public_class_method"})


def visibility_modifier(call: Node) -> str:
    """Return only modifiers applied to the current class or singleton class."""
    method = call.child_by_field_name("method")
    receiver = call.child_by_field_name("receiver")
    if method is None or (receiver is not None and receiver.type != "self"):
        return ""
    name = node_text(method)
    return name if name in VISIBILITIES or name in CLASS_VISIBILITIES else ""


def visibility_names(call: Node) -> list[str] | None:
    """A def expression yields its method name. Dynamic arguments remain unknown."""
    args = call.child_by_field_name("arguments")
    if args is None:
        return []
    values = [c for c in args.named_children if not c.is_extra]
    if len(values) == 1 and values[0].type == "array":
        values = [c for c in values[0].named_children if not c.is_extra]
    names = []
    for value in values:
        if value.type == "simple_symbol":
            names.append(node_text(value)[1:])
        elif value.type in {"string", "delimited_symbol"} and all(
            c.type == "string_content" for c in value.named_children
        ):
            names.append("".join(node_text(c) for c in value.named_children))
        elif value.type in {"method", "singleton_method"} and (
            name := value.child_by_field_name("name")
        ):
            names.append(node_text(name))
        else:
            return None
    return names
