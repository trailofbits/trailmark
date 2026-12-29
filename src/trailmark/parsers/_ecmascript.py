"""Shared JavaScript/TypeScript callable discovery and lexical ownership."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import chain

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    NodeOrigin,
    SourceLocation,
    TypeRef,
)
from trailmark.parsers._binding_index import record_unit, syntax_nodes
from trailmark.parsers._bindings import _guard_named_call, guard_call, namespace_receiver_matches
from trailmark.parsers._callable_syntax import (
    anonymous_class_name,
    callable_parent,
    unwrap_callable,
)
from trailmark.parsers._common import (
    _collect_throw_type,
    _extract_condition_text,
    add_contains_edge,
    compute_complexity,
    extract_call_name,
    link_cross_file_calls,
    make_location,
    node_text,
)
from trailmark.parsers._declarations import _runtime_target, prepare_call_bindings
from trailmark.parsers._ecmascript_imports import ImportBinding, import_bindings
from trailmark.parsers._nesting import nesting_diagnostic
from trailmark.parsers._walk import owned_syntax

CLASSES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
NAMESPACES = frozenset({"internal_module", "module"})
CALL_SITES = frozenset({"call_expression", "new_expression"})
_FIELDS = frozenset({"field_definition", "public_field_definition"})
_OUTER_EXPRESSIONS = frozenset({"class_heritage", "computed_property_name"})
_BRANCHES = frozenset(
    {
        "if_statement",
        "for_statement",
        "for_in_statement",
        "while_statement",
        "do_statement",
        "switch_case",
        "catch_clause",
        "ternary_expression",
    }
)
_MAX_NESTING = 48


def link_ecmascript_calls(graph: CodeGraph) -> None:
    """Resolve exact imported classes after their source declarations are merged."""
    link_cross_file_calls(graph)
    bind_imported_constructors(graph)


def bind_imported_constructors(graph: CodeGraph) -> None:
    """Point an imported class construction at its inspected constructor body."""
    constructors: dict[str, CodeUnit | None] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS:
            unit = graph.nodes[edge.target_id]
            if _is_constructor(unit):
                constructors[edge.source_id] = None if edge.source_id in constructors else unit
    for index, edge in enumerate(graph.edges):
        attributes = dict(edge.attributes)
        if (
            edge.kind != EdgeKind.CALLS
            or not attributes.get("import_binding")
            or not attributes.get("constructor_call")
            or attributes.get("binding_blocked")
        ):
            continue
        target = graph.nodes.get(edge.target_id)
        if target is None or target.kind != NodeKind.CLASS or target.origin != NodeOrigin.SOURCE:
            continue
        constructor = constructors.get(target.id)
        if constructor is not None:
            graph.edges[index] = replace(edge, target_id=constructor.id)


def _class_constructor(target: CodeUnit, graph: CodeGraph) -> CodeUnit | None:
    constructors = []
    for edge in graph.edges:
        if edge.kind != EdgeKind.CONTAINS or edge.source_id != target.id:
            continue
        unit = graph.nodes[edge.target_id]
        if _is_constructor(unit):
            constructors.append(unit)
    return constructors[0] if len(constructors) == 1 else None


def _is_constructor(unit: CodeUnit) -> bool:
    attributes = dict(unit.attributes)
    return (
        unit.kind == NodeKind.METHOD
        and unit.name == "constructor"
        and not attributes.get("ecmascript_static")
        and not attributes.get("declaration_only")
    )


CALLABLES = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "arrow_function",
        "function_expression",
        "generator_function",
        "method_definition",
        "function",
    }
)


def body_info(
    body: Node | None,
    path: str,
    *,
    parameters: Node | None = None,
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    """Collect ECMAScript body sites with the selected JS, TS, or TSX grammar."""
    sites = (
        site
        for region in (parameters, body)
        if region is not None and (region != parameters or region.named_child_count)
        for site in _execution_sites(region, parameters=region == parameters)
    )
    return _effects(sites, path)


def _effects(
    sites: Iterator[Node], path: str
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    branches: list[BranchInfo] = []
    exceptions: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    for node in sites:
        if node.type in _BRANCHES:
            branches.append(BranchInfo(make_location(node, path), _extract_condition_text(node)))
        if node.type == "throw_statement":
            _collect_throw_type(node, exceptions)
        if node.type in CALL_SITES and (name := _execution_name(node)):
            calls.append((name, node))
    return branches, exceptions, calls


def _class_regions(node: Node) -> tuple[list[Node], list[Node]]:
    """Evaluate heritage and computed keys before the ordered static elements."""
    definition = [
        child for child in node.named_children if child.type in {"class_heritage", "decorator"}
    ]
    static: list[Node] = []
    instance: list[Node] = []
    body = node.child_by_field_name("body")
    if body is None:
        return definition, instance
    for member in body.named_children:
        if member.type == "decorator":
            definition.append(member)
            continue
        if member.type == "class_static_block":
            static.append(member)
            continue
        if member.type in _FIELDS:
            modifiers = {child.type for child in member.children}
            if modifiers & {"declare", "abstract"}:
                continue
            definition.extend(member.children_by_field_name("decorator"))
            value = member.child_by_field_name("value")
            if value is not None:
                (static if "static" in modifiers else instance).append(value)
        elif member.type != "method_definition":
            continue
        # JavaScript fields use "property", while TS fields and all methods use "name".
        key = member.child_by_field_name("property") or member.child_by_field_name("name")
        if key is not None and key.type == "computed_property_name":
            definition.append(key)
    return definition + static, instance


def class_evaluation_anchor(node: Node) -> Node:
    """Locate the owner of failure evidence outside ordinary callable body spans."""
    current = node
    while current.type not in CALLABLES and (parent := current.parent) is not None:
        if current.type == "computed_property_name" and parent.type == "method_definition":
            # The method's span includes its name, which executes in the outer scope.
            if parent.parent is None:
                break
            current = node = parent.parent
            continue
        if parent.type in _FIELDS and parent.child_by_field_name("value") == current:
            body = parent.parent
            if (
                body is not None
                and body.parent is not None
                and not any(child.type == "static" for child in parent.children)
            ):
                return body.parent
        current = parent
    return node


def _execution_sites(
    body: Node, *, parameters: bool = False, classes_only: bool = False, depth: int = 0
) -> Iterator[Node]:
    """Include class evaluation sites while keeping method bodies with their owners."""
    boundaries = CALLABLES | CLASSES | {"ambient_declaration"}
    if parameters:
        boundaries |= {"decorator"}
    types = CLASSES | {"method_definition"}
    if not classes_only:
        types |= _BRANCHES | CALL_SITES | {"throw_statement"}
    for node in owned_syntax(body, types, boundaries=boundaries):
        if node.type in CLASSES:
            if depth < _MAX_NESTING:
                definition, _ = _class_regions(node)
                for region in definition:
                    # Preserve the existing callable-body walk of local decorators.
                    # Module collection only adds class initialization effects.
                    if classes_only and region.type == "decorator":
                        continue
                    yield from _execution_sites(region, depth=depth + 1)
        elif node.type == "method_definition" and depth < _MAX_NESTING:
            name = node.child_by_field_name("name")
            if name is not None and name.type == "computed_property_name":
                yield from _execution_sites(name, classes_only=classes_only, depth=depth + 1)
        else:
            yield node


def discover_callables(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    extract: Callable[[Node, str, str, str | None], str | None],
    add_calls: Callable[[list[tuple[str, Node]], str], None],
) -> None:
    """Preserve nested and anonymous bodies without implying their execution."""
    by_location = _callable_locations(graph, file_path)
    stack: list[tuple[int, str, str | None]] = [(root.end_byte + 1, module_id, None)]
    calls: dict[SourceLocation, Node] = {}
    instance_values: dict[str, list[Node]] = {}
    outer_scopes: dict[int, tuple[str, str | None]] = {}
    for node in _bounded_discovery(root, file_path, graph):
        if node.type in CALL_SITES:
            calls[make_location(node, file_path)] = node
            continue
        while node.start_byte >= stack[-1][0]:
            stack.pop()
        if node.type in _OUTER_EXPRESSIONS:
            if node.id in outer_scopes:
                stack.append((node.end_byte, *outer_scopes[node.id]))
            continue
        _, owner, class_owner = stack[-1]
        if node.type in CALLABLES:
            class_owner = _callable_class_owner(node, class_owner)
            node_id = _discover_callable(node, owner, class_owner, by_location, extract)
            if node_id is None:
                continue
            owner = node_id
        else:
            position = (node.start_point.row + 1, node.start_point.column)
            container = by_location.get(position) or _discover_container(
                node, owner, graph, file_path=file_path
            )
            if node.type in CLASSES:
                definition, instance_values[container] = _class_regions(node)
                # Callbacks in keys and heritage close over the defining scope,
                # even for a computed key inside a method's source span.
                for region in definition:
                    if region.type in _OUTER_EXPRESSIONS:
                        outer_scopes[region.id] = (owner, class_owner)
            owner = container
            class_owner = owner if node.type in CLASSES else None
        stack.append((node.end_byte, owner, class_owner))
    if instance_values:
        _collect_class_effects(root, module_id, instance_values, graph, file_path, add_calls)
    # Forward nested declarations are available only after discovery completes.
    _guard_discovered_calls(graph, calls, import_bindings(root, file_path, graph.language))


def _collect_class_effects(
    root: Node,
    module_id: str,
    instance_values: dict[str, list[Node]],
    graph: CodeGraph,
    path: str,
    add_calls: Callable[[list[tuple[str, Node]], str], None],
) -> None:
    """Class definitions execute in the enclosing scope. Instance values belong to the class."""

    def collect(owner: str, sites: Iterator[Node]) -> None:
        branches, exceptions, calls = _effects(sites, path)
        if branches or exceptions:
            graph.nodes[owner] = replace(
                graph.nodes[owner],
                branches=tuple(branches),
                exception_types=tuple(exceptions),
                cyclomatic_complexity=compute_complexity(branches),
            )
        add_calls(calls, owner)

    collect(module_id, _execution_sites(root, classes_only=True))
    for owner, instance in instance_values.items():
        if instance:
            collect(owner, chain.from_iterable(_execution_sites(value) for value in instance))


def _bounded_discovery(root: Node, file_path: str, graph: CodeGraph) -> list[Node]:
    containers = CALLABLES | CLASSES | NAMESPACES
    nodes = []
    enclosing: list[int] = []
    skipped_until = -1
    for node in syntax_nodes(root, containers | CALL_SITES | _OUTER_EXPRESSIONS):
        if node.start_byte < skipped_until:
            continue
        while enclosing and node.start_byte >= enclosing[-1]:
            enclosing.pop()
        if node.type in containers:
            if len(enclosing) >= _MAX_NESTING:
                graph.parse_diagnostics.append(nesting_diagnostic(node, file_path, graph.language))
                skipped_until = node.end_byte
                continue
            enclosing.append(node.end_byte)
        nodes.append(node)
    return nodes


def _discover_container(node: Node, owner: str, graph: CodeGraph, *, file_path: str) -> str:
    namespace = node.type in NAMESPACES
    name_node = node.child_by_field_name("name")
    name = node_text(name_node) if name_node is not None else anonymous_class_name(node)
    if name_node is not None and name_node.type == "string":
        name = name[1:-1]
    separator = "." if ":" in owner else ":"
    node_id = owner + separator + name
    attributes = ()
    if namespace and node_id in graph.nodes:
        if graph.nodes[node_id].kind not in {NodeKind.FUNCTION, NodeKind.METHOD}:
            return node_id
        attributes = (("merged_callable", node_id),)
        node_id += ".$namespace"
        if node_id in graph.nodes:
            return node_id
    if node_id in graph.nodes:
        node_id += f"@{node.start_point.row + 1}_{node.start_point.column}"
    graph.nodes[node_id] = CodeUnit(
        id=node_id,
        name=name,
        kind=NodeKind.NAMESPACE if namespace else NodeKind.CLASS,
        location=make_location(node, file_path),
        attributes=attributes,
    )
    if not namespace:
        record_unit(graph.nodes[node_id])
    add_contains_edge(graph, owner, node_id)
    return node_id


def _callable_class_owner(node: Node, owner: str | None) -> str | None:
    if node.type == "arrow_function" or (
        node.type == "method_definition"
        and node.parent is not None
        and node.parent.type == "class_body"
    ):
        return owner
    return None


def _discover_callable(
    node: Node,
    owner: str,
    class_owner: str | None,
    by_location: dict[tuple[int, int | None], str],
    extract: Callable[[Node, str, str, str | None], str | None],
) -> str | None:
    position = (node.start_point.row + 1, node.start_point.column)
    known = by_location.get(position)
    return known if known is not None else extract(node, _discovered_name(node), owner, class_owner)


def _callable_locations(graph: CodeGraph, path: str) -> dict[tuple[int, int | None], str]:
    return {
        (unit.location.start_line, unit.location.start_col): unit.id
        for unit in graph.nodes.values()
        if unit.location.file_path == path and unit.kind != NodeKind.MODULE
    }


def declared_name(node: Node, override: str | None) -> str | None:
    """Read a declaration name while retaining an explicit anonymous identity."""
    if override is not None:
        return override
    name = node.child_by_field_name("name")
    return node_text(name) if name is not None else None


def _guard_discovered_calls(
    graph: CodeGraph, calls: dict[SourceLocation, Node], imports: dict[str, ImportBinding]
) -> None:
    prepare_call_bindings(graph)
    aliases = {
        original: unit.id
        for unit in graph.nodes.values()
        if isinstance((original := dict(unit.attributes).get("merged_callable")), str)
    }
    maximum = max((k.count(".") for k in aliases), default=0)
    graph.edges[:] = [
        _construction_edge(
            _guard_context_call(edge, calls[edge.location], graph, aliases, maximum, imports),
            calls[edge.location],
            graph,
        )
        if edge.kind == EdgeKind.CALLS
        and not dict(edge.attributes).get("import_binding")
        and edge.location is not None
        and edge.location in calls
        else edge
        for edge in graph.edges
    ]


def _guard_context_call(
    edge: CodeEdge,
    occurrence: Node,
    graph: CodeGraph,
    aliases: dict[str, str],
    maximum: int,
    imports: dict[str, ImportBinding],
) -> CodeEdge:
    name = _execution_name(occurrence)
    if name.startswith(("this.", "super.")) and _class_initializer(occurrence):
        return replace(edge, target_id=name, confidence=EdgeConfidence.UNCERTAIN)
    constructor = occurrence.child_by_field_name("constructor")
    constructor = unwrap_callable(constructor) if constructor is not None else None
    if (
        occurrence.type == "new_expression"
        and constructor is not None
        and constructor.type == "identifier"
    ):
        edge = _guard_named_call(edge, occurrence, graph, name)
    else:
        edge = guard_call(edge, occurrence, graph=graph)
    imported = imports.get(name)
    if imported is not None and edge.target_id == edge.source_id.split(":", 1)[0] + ":" + name:
        return replace(
            edge,
            target_id=imported.target,
            confidence=EdgeConfidence.UNCERTAIN if imported.type_only else EdgeConfidence.INFERRED,
            attributes=(
                *edge.attributes,
                ("import_binding", True),
                ("binding_blocked", imported.type_only),
            ),
        )
    if aliases and "." in name:
        qualified = edge.source_id.split(":", 1)[0] + ":" + name
        target = _runtime_target(qualified, aliases, maximum=maximum)
        receiver = edge.source_id.split(":", 1)[0] + ":" + name.split(".", 1)[0]
        if (
            target != qualified
            and target in graph.nodes
            and namespace_receiver_matches(edge, occurrence, graph, receiver)
        ):
            return replace(edge, target_id=target)
    return edge


def _execution_name(node: Node) -> str:
    if node.type != "new_expression":
        return extract_call_name(node)
    constructor = node.child_by_field_name("constructor")
    constructor = unwrap_callable(constructor) if constructor is not None else None
    if constructor is not None and constructor.type in {"identifier", "member_expression"}:
        return node_text(constructor)
    return f"$constructor@{node.start_point.row + 1}_{node.start_point.column}"


def _construction_edge(edge: CodeEdge, occurrence: Node, graph: CodeGraph) -> CodeEdge:
    """Keep unknown construction sites while binding explicit local constructors."""
    if occurrence.type != "new_expression":
        return edge
    attributes = dict(edge.attributes)
    attributes["constructor_call"] = True
    target = graph.nodes.get(edge.target_id)
    if target is not None and target.kind == NodeKind.CLASS:
        constructor = _class_constructor(target, graph)
        return replace(
            edge,
            target_id=constructor.id if constructor is not None else target.id,
            confidence=EdgeConfidence.INFERRED,
            attributes=tuple(attributes.items()),
        )
    if target is None and not attributes.get("import_binding"):
        attributes["binding_blocked"] = True
        return replace(
            edge, confidence=EdgeConfidence.UNCERTAIN, attributes=tuple(attributes.items())
        )
    return replace(edge, attributes=tuple(attributes.items()))


def _class_initializer(occurrence: Node) -> bool:
    """Class field values use the class receiver; computed keys use the outer one."""
    parent = occurrence.parent
    while parent is not None:
        if parent.type in CALLABLES | {"computed_property_name"}:
            return False
        if parent.type in {"field_definition", "public_field_definition", "class_static_block"}:
            return True
        parent = parent.parent
    return False


def _discovered_name(node: Node) -> str:
    name = _callable_name(node)
    parent = callable_parent(node)
    if parent is not None and parent.type == "pair" and parent.parent is not None:
        name = f"{_object_binding(parent.parent)}.{name}"
    if (
        node.type == "method_definition"
        and node.parent is not None
        and node.parent.type == "object"
    ):
        name = f"{_object_binding(node.parent)}.{name}"
    return name


def _callable_name(node: Node) -> str:
    name = node.child_by_field_name("name")
    if name is not None and node.type not in {
        "function_expression",
        "function",
        "generator_function",
    }:
        return node_text(name)
    parent = callable_parent(node)
    if parent is not None:
        field = {
            "variable_declarator": "name",
            "assignment_expression": "left",
            "field_definition": "property",
            "public_field_definition": "name",
            "pair": "key",
        }.get(parent.type)
        if field is not None:
            binding = parent.child_by_field_name(field)
            if binding is not None:
                return node_text(binding).removeprefix("module.exports.").removeprefix("exports.")
        if parent.type == "export_statement":
            return "default"
    if name is not None:
        return node_text(name)
    return f"$lambda@{node.start_point.row + 1}_{node.start_point.column}"


def _object_binding(node: Node) -> str:
    parts = []
    current: Node | None = node
    while current is not None:
        parent = current.parent
        if parent is None:
            break
        field = {"variable_declarator": "name", "assignment_expression": "left", "pair": "key"}.get(
            parent.type
        )
        binding = parent.child_by_field_name(field) if field else None
        if binding is not None:
            parts.append(node_text(binding))
        if parent.type != "pair":
            break
        current = parent.parent
    return (
        ".".join(reversed(parts)) or f"$object@{node.start_point.row + 1}_{node.start_point.column}"
    )


def class_member_callable(node: Node, class_owner: str | None) -> bool:
    """Class methods and arrow-valued fields retain method metadata."""
    if class_owner is None:
        return False
    if node.type == "method_definition":
        return True
    parent = callable_parent(node)
    return (
        node.type == "arrow_function"
        and parent is not None
        and parent.type in {"field_definition", "public_field_definition"}
    )
