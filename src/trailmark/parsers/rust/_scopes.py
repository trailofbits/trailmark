"""Resolve calls to declarations and relative imports present in a Rust file."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import NamedTuple

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers.rust._verus import proof_callees


def _path_parts(node: Node | None) -> tuple[str, ...]:
    if node is None:
        return ()
    parts = []
    stack = [node]
    while stack:
        child = stack.pop()
        if child.named_children:
            stack.extend(reversed(child.named_children))
        else:
            parts.append(node_text(child))
    return tuple(parts)


def _use_bindings(node: Node) -> Iterator[tuple[tuple[str, ...], str, bool]]:
    """Keep qualification per leaf, including `use {::name as a, name as b}`."""
    stack: list[tuple[Node, tuple[str, ...], bool]] = [(node, (), True)]
    while stack:
        node, prefix, bare = stack.pop()
        if node.type == "scoped_use_list":
            prefix += _path_parts(node.child_by_field_name("path"))
            children = node.child_by_field_name("list")
            if children is not None:
                stack.append((children, prefix, False))
        elif node.type == "use_list":
            stack.extend((child, prefix, bare) for child in node.named_children)
        else:
            target = node
            if node.type == "use_as_clause":
                name = node.child_by_field_name("alias")
                if name is None:
                    continue
                target = node.child_by_field_name("path")
                if target is None:
                    continue
                alias = node_text(name)
            else:
                alias = "*" if node.type == "use_wildcard" else None
            path = prefix + _path_parts(target)
            yield path, alias or path[-1], bare and target.type == "identifier"


def _use_paths(node: Node) -> Iterator[tuple[tuple[str, ...], str]]:
    for path, alias, _ in _use_bindings(node):
        yield path, alias


class VerusScope(NamedTuple):
    """Module imports have item scope. Local macro_rules definitions have textual scope."""

    aliases: frozenset[str]
    definitions: dict[str, int]
    renames: dict[str, tuple[str, int]]

    def hides(self, name: str, position: int) -> bool:
        # The next invocation can start immediately after the closing brace.
        end = self.definitions.get(name)
        return end is not None and end <= position


def verus_scope(scope: Node) -> VerusScope:
    """Index each module once, keeping the earliest definition of each local macro."""
    imports: dict[str, list[tuple[str, ...]]] = {}
    definitions: dict[str, int] = {}
    renames: dict[str, tuple[str, int]] = {}
    blocked: set[str] = set()
    for item in scope.named_children:
        if item.type == "macro_definition":
            if name := item.child_by_field_name("name"):
                definitions.setdefault(node_text(name).removeprefix("r#"), item.end_byte)
        elif item.type == "use_declaration" and (arg := item.child_by_field_name("argument")):
            prev = item.prev_named_sibling
            while prev is not None and prev.is_extra:
                prev = prev.prev_named_sibling
            attributed = prev is not None and prev.type == "attribute_item"
            for path, alias, bare in _use_bindings(arg):
                if alias not in {"*", "_"}:
                    imports.setdefault(alias, []).append(path)
                    if bare:
                        renames[alias] = (path[0].removeprefix("r#"), item.start_byte)
                    if item.has_error or attributed:
                        blocked.add(alias)
    prelude = ("vstd", "prelude", "verus")
    allow_bare = "verus" not in blocked and imports.get("verus", [prelude]) == [prelude]
    aliases = frozenset(
        alias
        for alias, paths in imports.items()
        if alias not in blocked and (paths == [prelude] or (allow_bare and paths == [("verus",)]))
    )
    return VerusScope(aliases, definitions, renames)


def _lexical_scopes(source: str) -> Iterator[str]:
    module, _, function = source.partition(":")
    while function:
        yield f"{module}:{function}"
        function = function.rpartition(".")[0]
    yield module


class _Resolution(NamedTuple):
    graph: CodeGraph
    imports: dict[str, list[tuple[str, str, Node]]]
    locals: dict[tuple[str, str], list[str]]
    declarations: dict[str, Node]
    root: str
    external_root: bool = False
    import_origins: dict[SourceLocation, SourceLocation] | None = None


def _enclosing_block(node: Node) -> Node | None:
    parent = node.parent
    while parent is not None and parent.type != "block":
        parent = parent.parent
    return parent


def _visible(node: Node, location: SourceLocation | None) -> bool:
    parent = _enclosing_block(node)
    if parent is None or location is None:
        return True
    position = (location.start_line - 1, location.start_col or 0)
    return parent.start_point <= position < parent.end_point


def _block_start(node: Node) -> int:
    block = _enclosing_block(node)
    return block.start_byte if block is not None else 0


def _resolve_edge(edge: CodeEdge, context: _Resolution) -> CodeEdge:
    if edge.kind not in {EdgeKind.CALLS, EdgeKind.IMPLEMENTS} or dict(edge.attributes).get(
        "binding_blocked"
    ):
        return edge
    prefix = f"{edge.source_id.partition(':')[0]}:"
    if edge.target_id.startswith(prefix):
        name = edge.target_id.removeprefix(prefix)
        candidates = _bare_candidates(edge.source_id, name, context, edge.location)
        if len(candidates) > 1:
            # The provisional module:name ID belongs to the first definition.
            # No target configuration selects among competing #[cfg] bodies.
            return replace(
                edge,
                target_id=name,
                confidence=EdgeConfidence.UNCERTAIN,
                attributes=(*edge.attributes, ("binding_blocked", True)),
            )
        target = candidates[0] if candidates else None
    elif "." in edge.target_id:
        target = _receiver_target(edge, context)
    else:
        path = tuple(edge.target_id.split("::"))
        location = edge.location
        if location is not None and context.import_origins:
            location = context.import_origins.get(location, location)
        target = _path_target(path, edge.source_id, context, location)
    if target is None:
        return edge
    if edge.kind == EdgeKind.CALLS and context.graph.nodes[target].kind == NodeKind.MODULE:
        return edge
    return replace(edge, target_id=target)


def _member_target(
    scope: str, name: str, context: _Resolution, location: SourceLocation | None
) -> str | None:
    candidates = _member_candidates(scope, name, context, location)
    return candidates[0] if len(candidates) == 1 else None


def _member_candidates(
    scope: str, name: str, context: _Resolution, location: SourceLocation | None
) -> list[str]:
    candidates = [
        node_id
        for node_id in context.locals.get((scope, name), [])
        if _visible(context.declarations[node_id], location)
    ]
    # An inner block shadows a declaration with the same name in an outer block.
    if not candidates:
        return []
    nearest = max(_block_start(context.declarations[node_id]) for node_id in candidates)
    return [
        node_id for node_id in candidates if _block_start(context.declarations[node_id]) == nearest
    ]


def _binding_name(node_id: str, graph: CodeGraph, declarations: dict[str, Node]) -> str:
    name = declarations[node_id].child_by_field_name("name")
    return node_text(name) if name is not None else graph.nodes[node_id].name


def _receiver_target(edge: CodeEdge, context: _Resolution) -> str | None:
    # A unit struct can be a value receiver. Other receivers require type inference.
    receiver, _, name = edge.target_id.partition(".")
    owner = _bare_target(edge.source_id, receiver, context, edge.location)
    if owner is None:
        return None
    if context.graph.nodes[owner].kind not in {NodeKind.STRUCT, NodeKind.ENUM}:
        return None
    return _member_target(owner, name, context, edge.location)


def _bare_target(
    source: str,
    name: str,
    context: _Resolution,
    location: SourceLocation | None,
) -> str | None:
    candidates = _bare_candidates(source, name, context, location)
    return candidates[0] if len(candidates) == 1 else None


def _bare_candidates(
    source: str, name: str, context: _Resolution, location: SourceLocation | None
) -> list[str]:
    for scope in _lexical_scopes(source):
        owner = context.graph.nodes.get(scope)
        if owner is None or owner.kind not in {
            NodeKind.FUNCTION,
            NodeKind.METHOD,
            NodeKind.MODULE,
            NodeKind.TEMPLATE,
        }:
            continue
        # Even competing local definitions shadow a glob import or outer item.
        local = _member_candidates(scope, name, context, location)
        if local:
            return local
        candidate = _import_target(scope, name, context, location)
        if candidate:
            return [candidate]
        if owner.kind == NodeKind.MODULE:
            break
    return []


def _import_target(
    scope: str, name: str, context: _Resolution, location: SourceLocation | None
) -> str | None:
    visible = [
        (alias, target, _block_start(node))
        for alias, target, node in context.imports.get(scope, [])
        if alias in {name, "*"} and _visible(node, location)
    ]
    if not visible:
        return None
    nearest = max(start for _, _, start in visible)
    candidates = {
        _member_target(target, name, context, location) if alias == "*" else target
        for alias, target, start in visible
        if start == nearest
    } & context.graph.nodes.keys()
    return candidates.pop() if len(candidates) == 1 else None


def _module_scope(scope: str, context: _Resolution) -> str:
    for candidate in _lexical_scopes(scope):
        owner = context.graph.nodes.get(candidate)
        if owner is not None and owner.kind == NodeKind.MODULE:
            return candidate
    raise ValueError(f"Rust declaration has no enclosing module: {scope}")


def _path_start(
    path: list[str],
    source: str,
    context: _Resolution,
    location: SourceLocation | None,
) -> str | None:
    first = path.pop(0)
    if first == "crate":
        return None if context.external_root else context.root
    module = _module_scope(source, context)
    if first == "self":
        return module
    if first != "super":
        return _bare_target(source, first, context, location)
    while True:
        if module == context.root:
            return None
        module = _module_scope(module.rpartition(".")[0], context)
        if not path or path[0] != "super":
            return module
        path.pop(0)


def _path_target(
    path: tuple[str, ...],
    source: str,
    context: _Resolution,
    location: SourceLocation | None,
) -> str | None:
    if not path:
        return None
    remaining = list(path)
    target = _path_start(remaining, source, context, location)
    for name in remaining:
        if target is None:
            return None
        target = _member_target(target, name, context, location)
    return target


def _scope_members(
    graph: CodeGraph, declarations: dict[str, Node]
) -> dict[tuple[str, str], list[str]]:
    members: dict[tuple[str, str], list[str]] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS and edge.source_id in graph.nodes:
            member = graph.nodes[edge.target_id]
            if member.kind == NodeKind.SPECIFICATION:
                continue
            attrs = dict(member.attributes)
            if attrs.get("macro_template") or attrs.get("template_name_parameter"):
                continue
            name = _binding_name(edge.target_id, graph, declarations)
            members.setdefault((edge.source_id, name), []).append(edge.target_id)
    return members


def _local_impl_owners(context: _Resolution) -> dict[str, str]:
    owners: dict[str, str] = {}
    for edge in context.graph.edges:
        if edge.kind != EdgeKind.CONTAINS or edge.source_id in context.graph.nodes:
            continue
        scope, _, name = edge.source_id.rpartition(".")
        if scope not in context.graph.nodes:
            continue
        location = context.graph.nodes[edge.target_id].location
        target = _path_target(tuple(name.split("::")), scope, context, location)
        if target is not None and context.graph.nodes[target].kind in {
            NodeKind.STRUCT,
            NodeKind.ENUM,
            NodeKind.TRAIT,
        }:
            owners[edge.source_id] = target
    return owners


def _resolve_impl_owners(context: _Resolution) -> _Resolution:
    owners = _local_impl_owners(context)
    if not owners:
        return context
    context.graph.edges = [
        replace(_resolve_edge(edge, context), source_id=owners[edge.source_id])
        if edge.source_id in owners
        else edge
        for edge in context.graph.edges
    ]
    return context._replace(locals=_scope_members(context.graph, context.declarations))


def resolve_calls(
    graph: CodeGraph,
    uses: list[tuple[str, Node]],
    root: str,
    functions: dict[str, Node],
    source: bytes,
    *,
    import_origins: dict[SourceLocation, SourceLocation] | None = None,
    external_root: bool = False,
) -> _Resolution:
    """Link lexical helpers and retain the same-file import table for signatures."""
    imports: dict[str, list[tuple[str, str, Node]]] = {}
    context = _Resolution(
        graph,
        {},
        _scope_members(graph, functions),
        functions,
        root,
        external_root,
        import_origins,
    )
    for scope, node in uses:
        argument = node.child_by_field_name("argument")
        if argument is None:
            continue
        for path, alias in _use_paths(argument):
            target = _path_target(
                path,
                scope,
                context,
                make_location(node, graph.root_path),
            )
            if target is not None:
                imports.setdefault(scope, []).append((alias, target, node))
    context = context._replace(imports=imports)
    context = _resolve_impl_owners(context)
    graph.edges = [_resolve_edge(edge, context) for edge in graph.edges]
    for owner, node in functions.items():
        for head, path, region in proof_callees(node, source):
            location = make_location(head, graph.root_path)
            target = _path_target(path, owner, context, location)
            if target is not None and graph.nodes[target].kind in {
                NodeKind.FUNCTION,
                NodeKind.METHOD,
            }:
                graph.edges.append(
                    CodeEdge(
                        owner,
                        target,
                        EdgeKind.REFERENCES,
                        location=location,
                        attributes=(("reference_context", region), ("spelling", node_text(head))),
                    )
                )
    return context
