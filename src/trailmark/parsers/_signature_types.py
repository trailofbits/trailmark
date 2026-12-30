"""Local type dependencies inside compound parameter and result types."""

from __future__ import annotations

from collections.abc import Callable, Iterator

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TYPE_KINDS, CodeUnit, NodeKind
from trailmark.parsers._c_conditional_guards import conditional_target
from trailmark.parsers._common import node_text
from trailmark.parsers._simple import descendants, first_child_type


def _syntax(root: Node, unit: CodeUnit) -> Node | None:
    loc = unit.location
    if loc.start_col is None or loc.end_col is None:
        return None
    start = (loc.start_line - 1, loc.start_col)
    end = (loc.end_line - 1, loc.end_col)
    node = root.named_descendant_for_point_range(start, end)
    if node is None or node.end_point != end:
        return None
    if node.start_point == start:
        return node
    # The Zig frontend deliberately starts the public span after "pub".
    if (
        node.type == "function_declaration"
        and node.child_count > 1
        and node.children[0].type == "pub"
        and node.children[1].start_point == start
    ):
        return node
    return None


def _parameters(params: Node | None) -> Iterator[Node]:
    if params:
        for param in params.named_children:
            if ty := param.child_by_field_name("type"):
                yield ty


def _signature(decl: Node) -> Iterator[Node]:
    if decl.type == "spec":
        sig = decl.child_by_field_name("sigs")
        if sig:
            args = sig.child_by_field_name("args")
            if args:
                yield from args.children_by_field_name("args")
            if result := sig.child_by_field_name("ty"):
                yield result
        return

    if decl.type == "function_definition":
        # C nests the function declarator inside any result pointer.
        current = decl.child_by_field_name("declarator")
        while current and current.type != "function_declarator":
            current = current.child_by_field_name("declarator")
        if current:
            yield from _parameters(current.child_by_field_name("parameters"))
        if result := decl.child_by_field_name("type"):
            yield result
        return

    if decl.type not in {"function_declaration", "method_declaration", "function_item"}:
        return
    params = decl.child_by_field_name("parameters") or first_child_type(decl, {"parameters"})
    yield from _parameters(params)
    result = (
        decl.child_by_field_name("result")
        or decl.child_by_field_name("return_type")
        or decl.child_by_field_name("type")
    )
    if result and result.type == "parameter_list":
        yield from _parameters(result)
    elif result:
        yield result


def _leaves(ty: Node, language: str) -> Iterator[Node]:
    """Follow only type positions. Skip qualified paths, array lengths and expressions."""
    pending = [ty]
    while pending:
        part = pending.pop()
        if part.has_error:
            continue
        if part.type == "type_identifier" or (language == "zig" and part.type == "identifier"):
            yield part
        elif part.type in {"struct_specifier", "enum_specifier", "record_expr"}:
            if name := part.child_by_field_name("name"):
                if name.type == "record_name":
                    name = name.child_by_field_name("name")
                if name:
                    yield name
        elif part.type in {"generic_type", "reference_type", "ann_type"}:
            if arg := part.child_by_field_name("type_arguments"):
                pending.append(arg)
            if base := part.child_by_field_name("type") or part.child_by_field_name("ty"):
                pending.append(base)
        elif part.type in {"type_arguments", "type_elem", "tuple_type", "parenthesized_type"}:
            pending.extend(reversed(part.named_children))
        elif part.type in {"pointer_type", "nullable_type", "slice_type", "array_type"}:
            element = part.child_by_field_name("element") or part.child_by_field_name("type")
            if element:
                pending.append(element)
            elif language in {"go", "zig"}:
                # Zig places optional sentinel, length and alignment expressions first.
                children = [c for c in part.named_children if not c.is_extra]
                if children:
                    pending.append(children[-1])
        elif part.type == "error_union_type":
            if ok := part.child_by_field_name("ok"):
                pending.append(ok)
        elif part.type == "map_type":
            for field in ("value", "key"):
                if child := part.child_by_field_name(field):
                    pending.append(child)


def _hidden(decl: Node, unit: CodeUnit, language: str) -> set[str]:
    names = {p.name for p in unit.type_parameters}
    if language == "go" and (receiver := decl.child_by_field_name("receiver")):
        # The receiver can declare different parameter names from the type.
        for node in descendants(receiver):
            if node.type == "type_arguments":
                names.update(node_text(n) for n in node.named_children)
    if language == "zig":
        names.update(p.name for p in unit.parameters)
    return names


def _compatible(root: Node, target: CodeUnit, leaf: Node, language: str) -> bool:
    if language not in {"c", "erlang"}:
        return True
    syntax = _syntax(root, target)
    if not syntax:
        return False
    if language == "erlang":
        return syntax.type == "record_decl"
    # An anonymous typedef or another tag kind can have the same spelling.
    if not leaf.parent or syntax.type != leaf.parent.type or not syntax.child_by_field_name("name"):
        return False
    if syntax.start_byte <= leaf.start_byte:
        return True
    # A tag first introduced in the parameter list need not denote a later
    # definition. A file-scope forward declaration makes that tag visible.
    for child in root.named_children:
        if child.start_byte >= leaf.start_byte:
            break
        if (
            child.type == syntax.type
            and (tag := child.child_by_field_name("name"))
            and node_text(tag) == target.name
        ):
            return True
    return False


def _target(graph: CodeGraph, unit: CodeUnit, name: str) -> CodeUnit | None:
    module, _, owner = unit.id.partition(":")
    if graph.language == "zig":
        while "." in owner:
            owner = owner.rsplit(".", 1)[0]
            if local := graph.nodes.get(f"{module}:{owner}.{name}"):
                return local
    base = f"{module}:{name}"
    if graph.language == "c":
        base = conditional_target(graph, unit.id, name, unit.location.start_line) or base
    return graph.nodes.get(base)


def link_signature_types(
    root: Node,
    module: str,
    graph: CodeGraph,
    *,
    specs: dict[str, Node] | None = None,
    resolve: Callable[[CodeUnit, Node, str], CodeUnit | None] | None = None,
) -> None:
    """Link local declarations while the syntax tree can disambiguate type positions."""
    if resolve is None and not any(u.kind in TYPE_KINDS for u in graph.nodes.values()):
        return
    for unit in graph.nodes.values():
        if unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD} or dict(unit.attributes).get(
            "macro_template"
        ):
            continue
        decl = (
            specs.get(unit.id.removeprefix(module + ":"))
            if specs is not None
            else _syntax(root, unit)
        )
        if not decl:
            continue
        hidden = _hidden(decl, unit, graph.language) if resolve is None else set()
        linked: set[str] = set()
        for ty in _signature(decl):
            # A lexical resolver also owns simple names that generic lookup could shadow.
            if resolve is None and ty.type in {"identifier", "type_identifier"}:
                parent = ty.parent
                if (
                    graph.language != "go"
                    or parent is None
                    or (
                        parent.type != "variadic_parameter_declaration"
                        and parent.parent != decl.child_by_field_name("result")
                    )
                ):
                    continue
            for leaf in _leaves(ty, graph.language):
                name = node_text(leaf)
                if name in hidden:
                    continue
                target = resolve(unit, decl, name) if resolve else _target(graph, unit, name)
                if target is None or target.kind not in TYPE_KINDS or target.id in linked:
                    continue
                if not _compatible(root, target, leaf, graph.language):
                    continue
                linked.add(target.id)
                graph.edges.append(
                    CodeEdge(
                        source_id=unit.id,
                        target_id=target.id,
                        kind=EdgeKind.TYPE_USES,
                        attributes=(("type_name", name),),
                    )
                )
