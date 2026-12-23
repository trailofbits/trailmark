"""Resolve Tact extension calls and explicitly included trait methods."""

from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind
from trailmark.parsers._binding_index import lexical_declaration
from trailmark.parsers._common import node_text


def _declared_type(receiver: Node, functions: frozenset[str]) -> str | None:
    """Only an intact, visible parameter or local can supply a type."""
    parent = receiver.parent
    while parent is not None and parent.type not in functions:
        if parent.type in {"foreach_statement", "catch_clause"} and any(
            value.text == receiver.text
            for field in ("name", "key", "value")
            if (value := parent.child_by_field_name(field)) is not None
        ):
            return None
        parent = parent.parent
    scopes = functions | {"block_statement"}
    declaration = lexical_declaration(
        receiver,
        node_text(receiver),
        scopes=scopes,
        declarations=(
            ("parameter", "name"),
            ("let_statement", "name"),
            ("destruct_bind", "name"),
        ),
    )
    if declaration is None or declaration.has_error:
        return None
    alias = lexical_declaration(
        receiver, node_text(receiver), scopes=scopes, declarations=(("destruct_bind", "bind"),)
    )
    if alias is not None and alias.start_byte > declaration.start_byte:
        return None
    annotation = declaration.child_by_field_name("type")
    return (
        node_text(annotation)
        if annotation is not None and annotation.type == "type_identifier"
        else None
    )


def receiver_attributes(
    site: Node, receiver: Node | None, extension: str | None, functions: frozenset[str]
) -> tuple[Attribute, ...]:
    """Record only the syntax needed to link after merging the file graphs."""
    arguments = site.child_by_field_name("arguments")
    if site.has_error or arguments is None:
        return ()
    result: list[Attribute] = [
        ("tact_arguments", sum(child.type == "argument" for child in arguments.named_children))
    ]
    if receiver is None:
        name = site.child_by_field_name("name")
        if name is not None:
            result.append(("tact_global", node_text(name)))
    else:
        if receiver.type in {"static_call_expression", "method_call_expression"}:
            end = receiver.end_point
            result.append(("tact_result_of", f"{end.row + 1}:{end.column}"))
        elif receiver.type == "identifier":
            if name := _declared_type(receiver, functions):
                result.append(("tact_receiver", name))
        elif receiver.type == "self" and extension:
            result.append(("tact_receiver", extension))
        elif receiver.type == "string":
            result.append(("tact_receiver", "String"))
    return tuple(result)


def _inherited(
    graph: CodeGraph,
    owner: str,
    name: str,
    bases: dict[str, list[str]],
    methods: dict[tuple[str, str], list[CodeUnit]],
) -> str | None:
    """Require one concrete declaration across all explicit trait branches."""
    seen = {owner}
    candidates = set()
    pending = [(parent, {owner}) for parent in bases[owner]]
    while pending:
        parent, path = pending.pop()
        unit = graph.nodes.get(parent)
        if unit is None or unit.kind != NodeKind.TRAIT or parent in path:
            return None
        if parent in seen:
            continue
        seen.add(parent)
        targets = methods.get((parent, name), [])
        if not targets:
            pending.extend((base, path | {parent}) for base in bases.get(parent, ()))
        elif len(targets) != 1 or dict(targets[0].attributes).get("tact_abstract"):
            return None
        else:
            candidates.add(targets[0].id)
    return next(iter(candidates)) if len(candidates) == 1 else None


def link_calls(graph: CodeGraph) -> None:
    """Use a resolved call's declared return type for the next selector in a chain."""
    bases: dict[str, list[str]] = {}
    functions: dict[str, list[CodeUnit]] = {}
    extensions: dict[tuple[str, str], list[CodeUnit]] = {}
    methods: dict[tuple[str, str], list[CodeUnit]] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.INHERITS:
            bases.setdefault(edge.source_id, []).append(edge.target_id)
    for unit in graph.nodes.values():
        attrs = dict(unit.attributes)
        receiver = attrs.get("tact_extension")
        if unit.kind == NodeKind.FUNCTION:
            role = str(attrs["tact_role"])
            if receiver is None:
                functions.setdefault(role, []).append(unit)
            elif isinstance(receiver, str) and receiver:
                extensions.setdefault((receiver, role), []).append(unit)
        if unit.kind == NodeKind.METHOD:
            methods.setdefault((unit.id.rpartition(".")[0], str(attrs["tact_role"])), []).append(
                unit
            )

    # The tree walk emits an outer call before its receiver expression.
    returns: dict[tuple[str, str], str] = {}
    for index in reversed(range(len(graph.edges))):
        edge = graph.edges[index]
        if edge.kind != EdgeKind.CALLS or edge.location is None:
            continue
        location = edge.location
        attrs = dict(edge.attributes)
        count = attrs.pop("tact_arguments", None)
        if not isinstance(count, int):
            continue
        inner = attrs.pop("tact_result_of", None)
        global_name = attrs.pop("tact_global", None)
        receiver = attrs.get("tact_receiver")
        if isinstance(inner, str):
            receiver = returns.get((edge.source_id, inner))
        owner, _, name = edge.target_id.rpartition(".")
        target = None
        if isinstance(global_name, str):
            # An extension and an ordinary function can share a source name.
            # Their graph IDs depend on declaration order.
            available = functions.get(global_name, [])
            local = [u for u in available if u.location.file_path == location.file_path]
            candidates = local or available
            if len(candidates) == 1 and len(candidates[0].parameters) == count:
                target = candidates[0].id
            elif candidates or edge.target_id in graph.nodes:
                attrs["binding_blocked"] = True
                edge = replace(
                    edge,
                    target_id=f"{edge.source_id}.<global>.{global_name}",
                    confidence=EdgeConfidence.UNCERTAIN,
                )
        elif isinstance(receiver, str):
            matches = extensions.get((receiver, name), [])
            if len(matches) == 1 and len(matches[0].parameters) == count + 1:
                target = matches[0].id
        elif (
            owner in bases
            and edge.target_id not in graph.nodes
            and not attrs.get("binding_blocked")
        ):
            inherited = _inherited(graph, owner, name, bases, methods)
            if inherited is not None and len(graph.nodes[inherited].parameters) == count:
                target = inherited
            else:
                attrs["binding_blocked"] = True
                edge = replace(edge, confidence=EdgeConfidence.UNCERTAIN)
        if target and target != edge.target_id:
            attrs["binding_blocked"] = False
            edge = replace(edge, target_id=target, confidence=EdgeConfidence.INFERRED)
        unit = graph.nodes.get(edge.target_id)
        if (
            unit is not None
            and unit.return_type is not None
            and len(unit.parameters) == count + int(isinstance(receiver, str))
        ):
            returns[edge.source_id, f"{location.end_line}:{location.end_col}"] = (
                unit.return_type.name
            )
        graph.edges[index] = replace(edge, attributes=tuple(attrs.items()))
