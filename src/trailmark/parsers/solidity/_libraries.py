"""Bind direct library calls using inspected declarations and named Solidity imports."""

from pathlib import Path

from tree_sitter import Node

from trailmark.models._replace import replace
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._bindings import namespace_receiver_matches
from trailmark.parsers._common import node_text, planned_source
from trailmark.parsers._solidity_syntax import call_receiver


def import_targets(node: Node, file_path: str) -> tuple[str | None, list[tuple[str, str | None]]]:
    """Retain conflicting aliases even when the other file is outside the selection."""
    source = node.child_by_field_name("source")
    path = node_text(source)[1:-1] if source is not None else ""
    selected = (
        planned_source(str(Path(file_path).parent / path))
        if path.startswith(("./", "../")) and not node.has_error
        else None
    )
    module = selected[0] if selected and selected[1] == "solidity" else None
    names: list[tuple[str, str | None]] = []
    for i, child in enumerate(node.children):
        field = node.field_name_for_child(i)
        if field == "import_name":
            name = node_text(child)
            names.append((name, f"{module}:{name}" if module else None))
        elif field == "alias":
            # A namespace alias (import * as X) cannot name a library itself.
            target = names.pop()[1] if names else None
            names.append((node_text(child), target))
    return module, names


def _qualifiers(root: Node, file_path: str, module: str) -> dict[str, str]:
    aliases: dict[str, str | None] = {}
    for node in root.named_children:
        if node.type == "import_directive":
            _, names = import_targets(node, file_path)
        elif (name_node := node.child_by_field_name("name")) is not None:
            name = node_text(name_node)
            names = [(name, f"{module}:{name}" if node.type == "library_declaration" else None)]
        else:
            continue
        for alias, target in names:
            aliases[alias] = target if alias not in aliases else None
    return {name: target for name, target in aliases.items() if target}


def member_call(site: Node) -> tuple[str | None, str, int] | None:
    function = site.child_by_field_name("function")
    if function is None or site.has_error:
        return None
    if function.type == "expression" and len(function.named_children) == 1:
        function = function.named_children[0]
    args = [c for c in site.named_children if c.type == "call_argument"]
    if any(child.type == "call_struct_argument" for arg in args for child in arg.named_children):
        return None
    if function.type == "identifier":
        return None, node_text(function), len(args)
    receiver = call_receiver(site)
    member = function.child_by_field_name("property")
    if receiver is None or receiver.type != "identifier" or member is None:
        return None
    return node_text(receiver), node_text(member), len(args)


def mark_library_calls(root: Node, file_path: str, module: str, graph: CodeGraph) -> None:
    """Retain syntax and lexical proof until directory linking can inspect the target."""
    aliases = _qualifiers(root, file_path, module)
    if not aliases:
        return
    sites = {
        (n.end_point.row + 1, n.end_point.column): n
        for n in syntax_nodes(root, frozenset({"call_expression"}))
    }
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    derived = {e.source_id for e in graph.edges if e.kind == EdgeKind.INHERITS}
    for i, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS or edge.location is None or edge.target_id in graph.nodes:
            continue
        site = sites.get((edge.location.end_line, edge.location.end_col))
        if site is None or (member := member_call(site)) is None:
            continue
        alias, method, count = member
        owner = owners.get(edge.source_id, "")
        if alias is None:
            # A bare name must already have been localized to the caller's own
            # overload family, not an arbitrary free function of the same name.
            if (
                owner not in graph.nodes
                or graph.nodes[owner].kind != NodeKind.LIBRARY
                or edge.target_id != f"{owner}.{method}"
            ):
                continue
            library = owner
        elif (
            alias not in aliases
            or owner in derived
            or f"{owner}.{alias}" in graph.nodes
            or not namespace_receiver_matches(edge, site, graph, alias)
        ):
            continue
        else:
            library = aliases[alias]
        graph.edges[i] = replace(
            edge,
            attributes=(
                *edge.attributes,
                ("solidity_library_method", f"{library}.{method}"),
                ("solidity_arguments", count),
            ),
        )


def method_arity(unit: CodeUnit) -> int:
    """Include unnamed inputs which are absent from the named parameter list."""
    unnamed = dict(unit.attributes).get("solidity_arity")
    return int(unnamed) if isinstance(unnamed, str) else len(unit.parameters)


def resolve_library_calls(graph: CodeGraph) -> None:
    """Bind one accessible declaration of matching arity. Never infer argument types."""
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    libraries = {key for key, unit in graph.nodes.items() if unit.kind == NodeKind.LIBRARY}
    if not libraries:
        return
    methods: dict[tuple[str, int], list[str]] = {}
    for unit in graph.nodes.values():
        owner = owners.get(unit.id)
        if unit.kind == NodeKind.METHOD and owner in libraries:
            attrs = dict(unit.attributes)
            if "solidity_declaration_kind" in attrs:
                continue
            methods.setdefault((f"{owner}.{unit.name}", method_arity(unit)), []).append(unit.id)
    for i, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS or edge.target_id in graph.nodes:
            continue
        attrs = dict(edge.attributes)
        name = attrs.get("solidity_library_method")
        count = attrs.get("solidity_arguments")
        if not isinstance(name, str) or not isinstance(count, int):
            continue
        matches = methods.get((name, count), [])
        if len(matches) != 1:
            continue
        target = matches[0]
        visibility = dict(graph.nodes[target].attributes).get("solidity_visibility")
        if visibility == "private" and owners.get(edge.source_id) != owners[target]:
            continue
        # A bare call was already localized to its overload family. External
        # procedures can only be reached through an explicit receiver.
        if visibility == "external" and edge.target_id == name:
            continue
        graph.edges[i] = replace(edge, target_id=target, confidence=EdgeConfidence.INFERRED)
