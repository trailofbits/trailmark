"""Miden declaration types and same-module references."""

from __future__ import annotations

from collections import Counter

from tree_sitter import Node

from trailmark.analysis.proxies import unit_type_refs
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, Parameter, TypeRef
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._simple import first_child_type

# Miden recognizes primitive names before resolving local symbols.
_PRIMITIVES = frozenset(
    [
        "felt",
        "word",
        "i1",
        "i8",
        "i16",
        "i32",
        "i64",
        "i128",
        "u8",
        "u16",
        "u32",
        "u64",
        "u128",
        "u256",
    ]
)


def _value_type(node: Node) -> TypeRef | None:
    """Read one type. Result lists are only valid at the outermost result."""
    depth = 0
    while node.type != "type_ident":
        if node.type == "pointer_type":
            depth += 1
            if depth > 256:  # Miden's MAX_TYPE_EXPR_NESTING
                return None
        inner = first_child_type(node, {"type_expr", "pointer_type", "type_ident"})
        if inner is None:
            return None
        node = inner
    ref = TypeRef(node_text(node))
    for _ in range(depth):
        ref = TypeRef("ptr", generic_args=(ref,))
    return ref


def _incomplete(node: Node) -> bool:
    """Reject a path or pointer suffix recovered outside its declaration."""
    following = node.next_named_sibling
    while following is not None and following.type == "comment":
        following = following.next_named_sibling
    return node.has_error or (
        following is not None
        and following.is_error
        and node_text(following).startswith(("::", "<"))
    )


def _result_type(node: Node) -> TypeRef | None:
    expr = first_child_by_type(node, "type_expr")
    if expr is None or _incomplete(node):
        return None
    results = first_child_by_type(expr, "tuple_type")
    if results is None:
        return _value_type(expr)
    # Labels and named types both parse as type_ident. Keep only the last
    # element of each comma-delimited result, even with intervening comments.
    types: list[TypeRef] = []
    value: Node | None = None
    for part in results.children:
        if part.type in {"type_ident", "pointer_type"}:
            value = part
        elif part.type in {",", ")"}:
            if value is None or (ref := _value_type(value)) is None:
                return None
            types.append(ref)
            value = None
    return TypeRef("tuple", generic_args=tuple(types))


def signature(node: Node) -> tuple[tuple[Parameter, ...], TypeRef | None]:
    """Keep declared inputs independent of stack values and local storage."""
    params = node.child_by_field_name("params")
    if params is None:
        return (), None
    result = node.child_by_field_name("return_type")
    output = _result_type(result) if result is not None else None
    if params.has_error:
        return (), output
    inputs: list[Parameter] = []
    for part in params.named_children:
        if part.type != "param":
            continue
        name = part.child_by_field_name("name")
        value = part.child_by_field_name("type")
        if name is not None and value is not None:
            inputs.append(Parameter(node_text(name).strip('"'), _value_type(value)))
    return tuple(inputs), output


def bindings(root: Node) -> Counter[str]:
    """Types, imports, procedures and constants share one module namespace."""
    names: Counter[str] = Counter()
    for node in root.named_children:
        if name := node.child_by_field_name("name"):
            names[node_text(name).strip('"')] += 1
        elif node.type == "entrypoint":
            names["begin"] += 1
        elif path := node.child_by_field_name("path"):
            names[node_text(path).rsplit("::", 1)[-1].strip('"')] += 1
    return names


def declaration(
    node: Node, module: str, path: str, docstring: str | None
) -> tuple[CodeUnit, list[str]] | None:
    """Record simple aliases and struct fields without expanding aliases."""
    name = node.child_by_field_name("name")
    value = node.child_by_field_name("value")
    if name is None or value is None or _incomplete(node):
        return None
    refs: list[str] = []
    if struct := first_child_by_type(value, "struct_type"):
        kind = NodeKind.STRUCT
        fields = []
        for member in struct.named_children:
            key = member.child_by_field_name("name")
            field = member.child_by_field_name("type")
            if key is not None and field is not None:
                fields.append(f"{node_text(key)}: {node_text(field)}")
                refs.append(node_text(field))
        detail = ("masm_fields", ", ".join(fields))
    elif alias := first_child_by_type(value, "type_ident"):
        kind = NodeKind.TYPE
        refs.append(node_text(alias))
        detail = ("masm_alias", node_text(alias))
    else:
        return None
    unit = CodeUnit(
        id=f"{module}:{node_text(name)}",
        name=node_text(name),
        kind=kind,
        location=make_location(node, path),
        docstring=docstring,
        attributes=(("masm_public", first_child_by_type(node, "pub") is not None), detail),
    )
    return unit, refs


def link_types(graph: CodeGraph, names: Counter[str], declarations: dict[str, list[str]]) -> None:
    """Bind only unique local declarations."""
    if not declarations:
        return
    targets = {graph.nodes[key].name: key for key in declarations}
    for unit in graph.nodes.values():
        if names[unit.name] != 1:
            continue
        refs = declarations.get(unit.id)
        if refs is None:
            refs = [ref.name for ref in unit_type_refs(unit) if not ref.generic_args]
        for name in dict.fromkeys(refs):
            if name in targets and name not in _PRIMITIVES:
                graph.edges.append(
                    CodeEdge(
                        unit.id,
                        targets[name],
                        EdgeKind.TYPE_USES,
                        attributes=(("type_name", name),),
                    )
                )
