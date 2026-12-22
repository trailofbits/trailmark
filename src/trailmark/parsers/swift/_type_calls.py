"""Bind explicit Swift type calls to a unique, label-compatible declaration."""

from dataclasses import replace

from tree_sitter import Node, Point

from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._bindings import namespace_receiver_matches
from trailmark.parsers._common import first_child_by_type, node_text

_LOCAL = frozenset(
    {
        "type_parameter",
        "typealias_declaration",
        "enum_entry",
        "capture_list_item",
        "for_statement",
        "if_statement",
        "guard_statement",
        "while_statement",
        "switch_entry",
    }
)
type _Scopes = dict[str, list[tuple[Point, Point]]]


def _shadowed_names(root: Node) -> _Scopes:
    """Record where a type parameter, alias, case or pattern hides a nominal type."""
    spans: _Scopes = {}
    for node in syntax_nodes(root, _LOCAL):
        scope = node.parent
        if scope is None:
            continue
        start = scope.start_point
        if node.type == "typealias_declaration":
            names = node.children_by_field_name("name")[:1]
        elif node.type == "enum_entry":
            names = node.children_by_field_name("name")
        elif node.type == "type_parameter":
            scope = scope.parent
            names = [n for n in node.named_children if n.type == "type_identifier"]
        elif node.type == "capture_list_item":
            scope = scope.parent
            names = node.children_by_field_name("name")
        else:
            # A guard binding is visible *after* the guard. Loop and conditional
            # bindings are only visible inside the matching branch.
            if node.type == "guard_statement":
                start = node.end_point
            else:
                scope = first_child_by_type(node, "statements")
                if scope is None:
                    continue
                start = scope.start_point
            names = list(node.children_by_field_name("bound_identifier"))
            for pattern in node.named_children:
                if pattern.type in {"pattern", "switch_pattern"}:
                    for part in syntax_nodes(pattern, frozenset({"pattern"})):
                        names.extend(part.children_by_field_name("bound_identifier"))
        if scope is not None:
            for name in names:
                spans.setdefault(node_text(name), []).append((start, scope.end_point))
    return spans


def _modifiers(node: Node) -> set[str]:
    modifiers = first_child_by_type(node, "modifiers")
    return {node_text(m) for m in modifiers.named_children} if modifiers else set()


def type_call_attributes(node: Node) -> tuple[Attribute, ...]:
    """Swift calls use external labels, which can differ from parameter names."""
    if node.type not in {"init_declaration", "function_declaration"} or node.has_error:
        return ()
    initializer = node.type == "init_declaration"
    modifiers = _modifiers(node)
    if not initializer and not (
        {"static", "class"} & modifiers or any(c.type == "class" for c in node.children)
    ):
        return ()
    labels = []
    for parameter in node.named_children:
        if parameter.type != "parameter":
            continue
        name = parameter.child_by_field_name("external_name") or parameter.child_by_field_name(
            "name"
        )
        if name is None or name.type != "simple_identifier":
            return ()
        label = node_text(name)
        # Mark omissible labels on type methods. Constructors require exact labels.
        sibling = parameter.next_sibling
        if not initializer and sibling is not None and sibling.type == "=":
            label += "?"
        labels.append(label)
    key = "swift_init_labels" if initializer else "swift_static_labels"
    attributes: list[Attribute] = [(key, ",".join(labels))]
    parent = node.parent
    while parent is not None and parent.type != "source_file":
        if parent.type == "class_declaration":
            modifiers.update(_modifiers(parent))
        parent = parent.parent
    if modifiers & {"private", "fileprivate"}:
        attributes.append(("swift_file_scope", True))
    return tuple(attributes)


def guard_type_receiver(edge: CodeEdge, call: Node, graph: CodeGraph) -> CodeEdge:
    """Only consider simple type names, before a file merge loses lexical bindings."""
    receiver, _, member = edge.target_id.partition(".")
    if (
        not member.isidentifier()
        or not receiver.isidentifier()
        or not receiver.lstrip("_")[:1].isupper()
    ):
        return edge
    if receiver != "Self" and not namespace_receiver_matches(edge, call, graph, receiver):
        return replace(
            edge,
            confidence=EdgeConfidence.UNCERTAIN,
            attributes=(*edge.attributes, ("binding_blocked", True)),
        )
    return replace(edge, attributes=(*edge.attributes, ("swift_type_call", edge.target_id)))


def _mark_intact_callers(graph: CodeGraph, root: Node) -> None:
    """Allow a clean retry or confine remaining errors to other delimited bodies."""
    starts = set()
    pending = [root] if root.has_error else []
    while pending:
        node = pending.pop()
        if node.is_error or node.is_missing:
            return
        if node.type in {"function_declaration", "init_declaration", "deinit_declaration"}:
            if not node.has_error:
                starts.add((node.start_point.row + 1, node.start_point.column))
                continue
            body = node.child_by_field_name("body")
            if (
                body is None
                or body.type != "function_body"
                or not body.has_error
                or any(c.has_error for c in node.children if c != body)
                or body.child_count < 2
                or body.children[0].type != "{"
                or body.children[-1].type != "}"
                or body.children[0].is_missing
                or body.children[-1].is_missing
            ):
                return
            continue
        pending.extend(node.children)
    # The tree is unavailable when directory merging revisits a type call.
    for key, unit in graph.nodes.items():
        if unit.kind in {NodeKind.METHOD, NodeKind.FUNCTION} and (
            not root.has_error or (unit.location.start_line, unit.location.start_col) in starts
        ):
            graph.nodes[key] = replace(
                unit, attributes=(*unit.attributes, ("swift_intact_caller", True))
            )


def _compatible(site: CallSite, method: CodeUnit, caller: CodeUnit) -> bool:
    attrs = dict(method.attributes)
    if attrs.get("swift_file_scope") and site.location.file_path != method.location.file_path:
        return False
    constructor = method.name == "init"
    signature = attrs.get("swift_init_labels" if constructor else "swift_static_labels")
    if not isinstance(signature, str):
        return False
    if site.gaps and not (
        site.gaps == ("source_parse_errors",) and dict(caller.attributes).get("swift_intact_caller")
    ):
        return False
    if constructor:
        return site.syntax.endswith(")") and signature == ",".join(
            arg.name or "_" for arg in site.arguments
        )
    labels = signature.split(",") if signature else []
    if len(method.parameters) != len(labels):
        return False
    index = 0
    for i, label in enumerate(labels):
        if index < len(site.arguments):
            arg = site.arguments[index]
            param_type = method.parameters[i].type_ref
            trailing = (
                index == len(site.arguments) - 1
                and site.syntax.endswith("}")
                and arg.expression.startswith("{")
                and arg.name is None
                and param_type is not None
                and "->" in param_type.name
            )
            if trailing or (arg.name or "_") == label.removesuffix("?"):
                index += 1
                continue
        if not label.endswith("?"):
            return False
    return index == len(site.arguments)


def _enclosing_type(caller: str, owners: dict[str, str], graph: CodeGraph) -> str | None:
    seen = set()
    while caller in owners and caller not in seen:
        seen.add(caller)
        caller = owners[caller]
        if graph.nodes[caller].kind in {NodeKind.CLASS, NodeKind.STRUCT, NodeKind.ENUM}:
            return caller
    return None


def bind_type_calls(graph: CodeGraph, root: Node | None = None) -> None:
    """Recheck a file's bindings when other files add types or overloads."""
    if root is not None and (root.has_error or graph.parse_diagnostics):
        _mark_intact_callers(graph, root)
    shadowed = _shadowed_names(root) if root is not None else {}
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    types: dict[str, list[str]] = {}
    methods: dict[tuple[str, str], list[CodeUnit]] = {}
    functions = set()
    for unit in graph.nodes.values():
        if unit.kind in {NodeKind.CLASS, NodeKind.STRUCT, NodeKind.ENUM}:
            types.setdefault(unit.name, []).append(unit.id)
        elif unit.kind == NodeKind.FUNCTION:
            functions.add(unit.name)
        elif unit.kind == NodeKind.METHOD and unit.id in owners:
            methods.setdefault((owners[unit.id], unit.name), []).append(unit)
    sites = {(s.caller_id, s.location): s for s in graph.call_sites.values()}
    for i, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS:
            continue
        attributes = dict(edge.attributes)
        if attributes.get("binding_blocked"):
            continue
        qualified = attributes.get("swift_type_call")
        name = attributes.get("bare_name") or attributes.get("swift_constructor")
        current = graph.nodes.get(edge.target_id)
        if isinstance(qualified, str):
            name, _, method = qualified.partition(".")
        elif isinstance(name, str):
            method = "init"
            if current is not None and current.kind != NodeKind.MODULE and current.name != "init":
                continue
        else:
            continue
        if name in shadowed and edge.location is not None:
            position = Point(edge.location.start_line - 1, edge.location.start_col or 0)
            if any(start <= position < end for start, end in shadowed[name]):
                graph.edges[i] = replace(
                    edge,
                    target_id=f"{edge.source_id}.$binding.{qualified or name}",
                    confidence=EdgeConfidence.UNCERTAIN,
                    attributes=(*edge.attributes, ("binding_blocked", True)),
                )
                continue
        type_ids = types.get(name, [])
        owner = None
        if name == "Self":
            owner = _enclosing_type(edge.source_id, owners, graph)
        elif len(type_ids) == 1 and name not in functions and type_ids[0].split(":", 1)[-1] == name:
            owner = type_ids[0]
        candidates = methods.get((owner, method), []) if owner else []
        site = sites.get((edge.source_id, edge.location))
        if (
            len(candidates) == 1
            and site is not None
            and _compatible(site, candidates[0], graph.nodes[edge.source_id])
        ):
            graph.edges[i] = replace(
                edge, target_id=candidates[0].id, confidence=EdgeConfidence.INFERRED
            )
        elif current is not None:
            # An overload can appear in another file. A module with the same
            # name as a callable must not become the target either.
            graph.edges[i] = replace(
                edge,
                target_id=qualified if isinstance(qualified, str) else f"$constructor.{name}",
                confidence=EdgeConfidence.UNCERTAIN,
            )
