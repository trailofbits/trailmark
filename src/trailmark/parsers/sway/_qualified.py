"""Resolve explicit calls to inherent methods on local Sway structs."""

from collections import Counter
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import descendants


def _name(node: Node) -> str:
    name = node.child_by_field_name("name")
    return node_text(name) if name else ""


def _type(node: Node) -> str:
    typed = node.child_by_field_name("type")
    if typed and typed.type == "generic_type":
        typed = typed.child_by_field_name("type")
    return node_text(typed) if typed and typed.type == "type_identifier" else ""


def _parameters(node: Node) -> set[str]:
    params = node.child_by_field_name("type_parameters")
    return (
        {node_text(n) for n in params.named_children if n.type == "type_identifier"}
        if params
        else set()
    )


def _general_impl(impl: Node) -> bool:
    """Only a blanket inherent impl can apply without knowing concrete type arguments."""
    if impl.child_by_field_name("trait") or any(
        c.type == "where_clause" for c in impl.named_children
    ):
        return False
    params = _parameters(impl)
    owner = impl.child_by_field_name("type")
    if owner is None or owner.has_error or _type(impl) in params:
        return False
    args = owner.child_by_field_name("type_arguments")
    if args is None:
        return not params
    names = [node_text(c) for c in args.named_children if "comment" not in c.type]
    return len(names) == len(params) and set(names) == params


def _receiver(
    call: Node, fields: dict[tuple[str, str], str], blocked: set[int]
) -> tuple[str, str, bool] | None:
    callee = call.child_by_field_name("function")
    if callee is None or call.has_error:
        return None
    ancestor = call.parent
    params: set[str] = set()
    owner = ""
    has_self = False
    while ancestor:
        if ancestor.id in blocked:
            return None
        if ancestor.type == "function_item":
            params.update(_parameters(ancestor))
            arguments = ancestor.child_by_field_name("parameters")
            has_self = bool(
                arguments and any(c.type == "self_parameter" for c in arguments.named_children)
            )
        if ancestor.type == "impl_item":
            params.update(_parameters(ancestor))
            owner = _type(ancestor)
            break
        ancestor = ancestor.parent
    if callee.type == "scoped_identifier":
        path = callee.child_by_field_name("path")
        if path is not None and path.type == "identifier":
            name = node_text(path)
            target = owner if name == "Self" else name
            if target not in params:
                return target, _name(callee), False
    if callee.type == "field_expression" and has_self and owner not in params:
        field = callee.child_by_field_name("value")
        method = callee.child_by_field_name("field")
        if field and field.type == "field_expression" and method:
            value = field.child_by_field_name("value")
            key = field.child_by_field_name("field")
            if value and value.type == "self" and key:
                return fields.get((owner, node_text(key)), ""), node_text(method), True
    return None


def bind_inherent_calls(root: Node, graph: CodeGraph, module: str, path: str) -> None:
    structs = [n for n in root.named_children if n.type == "struct_item"]
    names = Counter(_name(n) for n in structs)
    fields: dict[tuple[str, str], str] = {}
    for struct in structs:
        if names[_name(struct)] != 1:
            continue
        parameters = _parameters(struct)
        body = struct.child_by_field_name("body")
        if body is not None:
            for field in body.named_children:
                if field.type == "field_declaration" and _type(field) not in parameters:
                    key = _name(struct), _name(field)
                    fields[key] = _type(field) if key not in fields else ""

    methods: dict[tuple[str, str], tuple[bool, int] | None] = {}
    for impl in root.named_children:
        if impl.type != "impl_item" or names[owner := _type(impl)] != 1:
            continue
        body = impl.child_by_field_name("body")
        if body is None:
            continue
        general = _general_impl(impl)
        for item in body.named_children:
            if item.type != "function_item":
                continue
            key = owner, _name(item)
            params = item.child_by_field_name("parameters")
            if key in methods or not general or not params or params.has_error:
                methods[key] = None
            else:
                methods[key] = (
                    any(n.type == "self_parameter" for n in params.named_children),
                    sum(n.type == "parameter" for n in params.named_children),
                )
    if not methods:
        return
    calls = {}
    blocked = set()
    for node in descendants(root):
        if node.type == "call_expression":
            calls[make_location(node, path)] = node
        elif node.type in {"use_declaration", "struct_item", "type_item"}:
            parent = node.parent
            if parent and parent.type == "block":
                blocked.add(parent.id)
    for i, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS or edge.location is None or edge.target_id in graph.nodes:
            continue
        call = calls.get(edge.location)
        receiver = _receiver(call, fields, blocked) if call else None
        if not call or not receiver:
            continue
        owner, method, instance = receiver
        target = graph.nodes.get(f"{module}:{owner}.{method}")
        args = call.child_by_field_name("arguments")
        if target is None or target.kind != NodeKind.METHOD or args is None:
            continue
        arity = sum("comment" not in n.type for n in args.named_children)
        if methods.get((owner, method)) == (instance, arity):
            graph.edges[i] = replace(edge, target_id=target.id, confidence=EdgeConfidence.INFERRED)
