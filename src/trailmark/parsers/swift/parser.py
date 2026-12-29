"""Swift language parser using tree-sitter."""

from __future__ import annotations

import re
from dataclasses import replace
from functools import partial
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    TypeRef,
)
from trailmark.parsers._binding_index import binding_scope
from trailmark.parsers._bindings import guard_call
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    collect_body_info,
    compute_complexity,
    extract_type_parameters,
    first_child_by_type,
    link_cross_file_calls,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._declarations import (
    add_callable,
    add_type,
    bind_lexical_calls,
    callable_scope,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._nesting import bounded_nesting
from trailmark.parsers._nominal import NominalBases
from trailmark.parsers._swift_syntax import (
    generic_suffix,
    split_qualifier,
    swift_callee,
    swift_full_call,
    swift_start,
)
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.swift._bases import collect_bases
from trailmark.parsers.swift._recovery import recover_declarations
from trailmark.parsers.swift._type_calls import (
    bind_type_calls,
    guard_type_receiver,
    may_have_implicit_initializers,
    type_call_attributes,
)

_EXTENSIONS = (".swift",)

# Branch-like constructs that contribute to cyclomatic complexity.
_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "guard_statement",
        "for_statement",
        "while_statement",
        "repeat_while_statement",
        "switch_entry",
        "do_statement",
        "catch_block",
    }
)

# Swift uses `throw <expr>` to raise errors.
_THROW_TYPES = frozenset({"throw_statement"})

# Node types that identify a type at a call or parameter position.
_SWIFT_TYPE_NODES = frozenset(
    {
        "user_type",
        "type_identifier",
        "optional_type",
        "array_type",
        "dictionary_type",
        "tuple_type",
        "function_type",
    }
)

# Class-like declarations that can contain methods.
_CLASS_LIKE_KIND = {
    "class": NodeKind.CLASS,
    "actor": NodeKind.CLASS,
    "struct": NodeKind.STRUCT,
    "enum": NodeKind.ENUM,
    "protocol": NodeKind.INTERFACE,
    "extension": NodeKind.CLASS,
}


class SwiftParser:
    """Parses Swift source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "swift"

    def __init__(self) -> None:
        self._parser = Parser(get_language("swift"))

    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single Swift file into a CodeGraph."""
        bases = NominalBases()
        graph = self._parse_file(bases, file_path)
        bases.link(graph)
        return graph

    @binding_scope
    def _parse_file(self, bases: NominalBases, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        root = self._parser.parse(source).root_node
        graph = CodeGraph(language="swift", root_path=file_path)
        module_id = module_id_from_path(file_path)
        add_module_node(root, file_path, module_id, graph)
        root = recover_declarations(self._parser, source, root)
        with callable_scope(graph):
            for child in root.named_children:
                _visit_top_level_node(child, file_path, module_id, graph)
        _merge_extensions(graph)
        bind_lexical_calls(graph)
        _bind_self_calls(graph)
        collect_source_evidence(root, file_path, graph, source=source)
        bind_type_calls(graph, root)
        collect_bases(bases, graph, module_id, root)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all .swift files under dir_path into a merged graph."""
        bases = NominalBases()
        return parse_directory(
            partial(self._parse_file, bases),
            "swift",
            dir_path,
            _EXTENSIONS,
            link_calls=partial(_link_directory, bases),
        )


def _link_directory(bases: NominalBases, graph: CodeGraph) -> None:
    """Resolve members of the merged types before materializing unresolved proxies."""
    link_cross_file_calls(graph)
    _merge_extensions(graph)
    bind_lexical_calls(graph)
    _bind_self_calls(graph)
    bind_type_calls(graph)
    bases.link(graph)


def _visit_top_level_node(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    if child.type == "function_declaration":
        _extract_function(child, file_path, module_id, module_id, graph)
    elif child.type == "class_declaration":
        _extract_class_like(child, file_path, module_id, graph)
    elif child.type == "protocol_declaration":
        _extract_protocol(child, file_path, module_id, graph)
    elif child.type == "import_declaration":
        _extract_import(child, graph)


def _extract_protocol(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a Swift `protocol X { ... }` as an INTERFACE node."""
    name_node = first_child_by_type(node, "type_identifier")
    if name_node is None:
        return
    proto_name = node_text(name_node)
    proto_id = f"{module_id}:{proto_name}"
    unit = CodeUnit(
        id=proto_id,
        name=proto_name,
        kind=NodeKind.INTERFACE,
        location=make_location(node, file_path),
        type_parameters=extract_type_parameters(node),
    )
    add_type(graph, unit)
    add_contains_edge(graph, module_id, proto_id)
    body = first_child_by_type(node, "protocol_body")
    if body is None:
        return
    for member in body.children:
        if member.type in {"protocol_function_declaration", "init_declaration"}:
            _extract_function(member, file_path, module_id, proto_id, graph)


@bounded_nesting
def _extract_class_like(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    container_id: str | None = None,
) -> None:
    """Extract a class/struct/enum/protocol/extension and its methods."""
    kind = _class_kind(node)
    if kind is None:
        return
    name_node = node.child_by_field_name("name") or first_child_by_type(node, "type_identifier")
    if name_node is None:
        return
    class_name = node_text(name_node)
    while "<" in class_name and re.search(r"<[^<>]*>", class_name):
        class_name = re.sub(r"<[^<>]*>", "", class_name)
    class_id = f"{container_id}.{class_name}" if container_id else f"{module_id}:{class_name}"
    extension = any(c.type == "extension" for c in node.children)
    if may_have_implicit_initializers(node, extension=extension):
        # A conformance can be declared in a different file, even in an empty
        # extension. Use the same nominal path as the extension index.
        graph._parse_state.swift_implicit_initializers.add(class_id.split(":", 1)[-1])
    unit = CodeUnit(
        id=class_id,
        name=class_name,
        kind=kind,
        location=make_location(node, file_path),
        type_parameters=extract_type_parameters(node),
    )
    if not extension or class_id not in graph.nodes:
        if extension:
            unit = replace(
                unit, kind=NodeKind.NAMESPACE, attributes=(("swift_extension_target", class_name),)
            )
        add_type(graph, unit)
        add_contains_edge(graph, container_id or module_id, class_id)

    body = first_child_by_type(node, "class_body")
    if body is None:
        body = first_child_by_type(node, "enum_class_body")
    if body is None:
        return
    for member in body.children:
        if member.type in {"function_declaration", "init_declaration", "deinit_declaration"}:
            _extract_function(member, file_path, module_id, class_id, graph)
        elif member.type == "class_declaration":
            _extract_class_like(member, file_path, module_id, graph, class_id)
        elif member.type == "property_declaration":
            # SwiftUI view builders can contain callbacks without an enclosing
            # function. Give these closures the same identity as method closures.
            name = member.child_by_field_name("name")
            value = member.child_by_field_name("computed_value")
            if name is not None and node_text(name) == "body" and value is not None:
                _nested_functions(value, file_path, module_id, class_id, graph)


def _class_kind(node: Node) -> NodeKind | None:
    """Determine which class-like kind a class_declaration represents."""
    for child in node.children:
        if child.type in _CLASS_LIKE_KIND:
            return _CLASS_LIKE_KIND[child.type]
    return None


@bounded_nesting
def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
    *,
    name_override: str | None = None,
) -> None:
    """Extract a Swift function or method."""
    # The name of an operator overload can be an anonymous token such as ==.
    name_node = node.child_by_field_name("name")
    if node.type == "deinit_declaration":
        name_override = "deinit"
    if name_node is None and name_override is None:
        return
    func_name = name_override or (node_text(name_node) if name_node is not None else "")
    nested = graph.nodes[container_id].kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    is_method = container_id != module_id and not nested
    func_id = (
        f"{container_id}.{func_name}"
        if container_id != module_id
        else f"{container_id}:{func_name}"
    )

    unit, calls, body = _function_unit(
        node,
        file_path,
        func_id=func_id,
        func_name=func_name,
        kind=NodeKind.METHOD if is_method else NodeKind.FUNCTION,
    )
    func_id = add_callable(graph, unit)
    add_contains_edge(graph, container_id, func_id)

    _nested_functions(body, file_path, module_id, func_id, graph)
    _add_call_edges(calls, func_id, file_path, graph)


def _function_unit(
    node: Node,
    file_path: str,
    *,
    func_id: str,
    func_name: str,
    kind: NodeKind,
) -> tuple[CodeUnit, list[tuple[str, Node]], Node | None]:
    params = _extract_parameters(node)
    return_type = _extract_return_type(node)
    body = first_child_by_type(node, "function_body")
    if node.type == "lambda_literal":
        body = first_child_by_type(node, "statements")

    branches, exception_types, calls = _collect_func_body(body, file_path)
    complexity = compute_complexity(branches)

    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=kind,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        type_parameters=extract_type_parameters(node),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        attributes=type_call_attributes(node),
    )
    return unit, calls, body


def _nested_functions(
    body: Node | None,
    file_path: str,
    module_id: str,
    func_id: str,
    graph: CodeGraph,
) -> None:
    pending = [body] if body is not None else []
    while pending:
        for deferred in walk_owned(
            pending.pop(),
            boundaries=frozenset(
                {
                    "function_declaration",
                    "lambda_literal",
                    "class_declaration",
                    "object_declaration",
                }
            ),
        ):
            if _is_defer_body(deferred):
                statements = first_child_by_type(deferred, "statements")
                if statements is not None:
                    pending.append(statements)
            elif deferred.type in {"function_declaration", "lambda_literal"}:
                name = deferred.child_by_field_name("name")
                nested_name = (
                    node_text(name)
                    if deferred.type == "function_declaration" and name is not None
                    else f"$lambda@{deferred.start_point.row + 1}_{deferred.start_point.column}"
                )
                _extract_function(
                    deferred, file_path, module_id, func_id, graph, name_override=nested_name
                )


def _extract_parameters(node: Node) -> list[Parameter]:
    """Extract parameters from a function_declaration."""
    params: list[Parameter] = []
    for child in node.children:
        if child.type == "parameter":
            _extract_single_param(child, params)
    return params


def _extract_single_param(decl: Node, params: list[Parameter]) -> None:
    """Extract one parameter's name and type."""
    name = ""
    type_ref: TypeRef | None = None
    for child in decl.children:
        if child.type == "simple_identifier":
            name = node_text(child)
        elif child.type in _SWIFT_TYPE_NODES and type_ref is None:
            type_ref = TypeRef(name=node_text(child))
    if name:
        params.append(Parameter(name=name, type_ref=type_ref))


def _extract_return_type(node: Node) -> TypeRef | None:
    """Find the return type that follows `->`."""
    saw_arrow = False
    for child in node.children:
        if child.type == "->":
            saw_arrow = True
            continue
        if saw_arrow and child.type in _SWIFT_TYPE_NODES:
            return TypeRef(name=node_text(child))
    return None


def _collect_func_body(
    body: Node | None,
    file_path: str,
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    branches: list[BranchInfo] = []
    exception_types: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    pending = [body] if body is not None else []
    boundaries = frozenset(
        {"function_declaration", "lambda_literal", "class_declaration", "object_declaration"}
    )
    while pending:
        current = pending.pop()
        collect_body_info(
            current,
            file_path,
            _BRANCH_NODE_TYPES,
            None,
            _THROW_TYPES,
            branches,
            exception_types,
            calls,
            skip_types=boundaries,
        )
        for node in walk_owned(current, boundaries=boundaries):
            if node.type in {"call_expression", "constructor_expression"}:
                if name := _swift_call_name(node):
                    calls.append((name, node))
            elif node.type == "comparison_expression":
                suffix = generic_suffix(node)
                if suffix is not None and suffix.type == "lambda_literal":
                    calls.append(("$constructor." + node_text(node.children[0]), node))
            elif _is_defer_body(node):
                statements = first_child_by_type(node, "statements")
                if statements is not None:
                    pending.append(statements)
    return branches, exception_types, calls


def _swift_call_name(node: Node) -> str:
    """Separate invocations from Swift subscripts and unapplied method references."""
    if node.type == "constructor_expression":
        constructed = node.child_by_field_name("constructed_type")
        if constructed is None:
            return ""
        parts = [node_text(c) for c in constructed.named_children if c.type == "type_identifier"]
        return "$constructor." + ".".join(parts) if parts else ""
    if not node.named_children or _is_defer_call(node):
        return ""
    callee = swift_callee(node)
    suffix = first_child_by_type(node, "call_suffix")
    if suffix is None:
        return ""
    args = first_child_by_type(suffix, "value_arguments")
    if args is not None:
        if args.children and args.children[0].type == "[":
            return ""
        if any(arg.child_by_field_name("reference_specifier") for arg in args.named_children):
            return ""
        # Swift parses unsafe (x, y) as a marker on a tuple, but unsafe(x) as a call.
        if callee.text == b"unsafe" and callee.end_byte < args.start_byte:
            return ""
    if callee.type == "self_expression":
        # A callable instance uses the same lookup as self.callAsFunction(...).
        return "self.callAsFunction"
    if callee.type == "prefix_expression":
        operation = callee.child_by_field_name("operation")
        target = callee.child_by_field_name("target")
        if operation is not None and operation.type == "." and target is not None:
            return split_qualifier(node) + "." + node_text(target)
    if callee.type in {
        "lambda_literal",
        "call_expression",
        "tuple_expression",
        "postfix_expression",
        "array_literal",
        "dictionary_literal",
    }:
        # Some grammar versions wrap a call with arguments and its trailing
        # closure in a second call_expression. There is only one invocation.
        if callee.type == "call_expression" and args is None:
            return ""
        return f"$indirect@{node.start_point.row + 1}_{node.start_point.column}_{node.end_byte}"
    if callee.type in {"simple_identifier", "navigation_expression"}:
        start = swift_start(node)
        return (callee.text or b"")[start.start_byte - callee.start_byte :].decode(errors="replace")
    return ""


def _add_call_edges(
    calls: list[tuple[str, Node]],
    source_id: str,
    file_path: str,
    graph: CodeGraph,
) -> None:
    for call_name, call_node in calls:
        full = swift_full_call(call_node)
        start = swift_start(full)
        location = make_location(full, file_path)
        location = replace(
            location, start_line=start.start_point.row + 1, start_col=start.start_point.column
        )
        confidence = EdgeConfidence.CERTAIN if "." not in call_name else EdgeConfidence.INFERRED
        attributes = (("bare_name", call_name),) if call_name.isidentifier() else ()
        if call_name.startswith("$constructor."):
            attributes = (("swift_constructor", call_name.removeprefix("$constructor.")),)
            confidence = EdgeConfidence.UNCERTAIN
        elif call_name.startswith((".", "$indirect@")):
            confidence = EdgeConfidence.UNCERTAIN
        elif (
            call_name.startswith(("self.", "self?.")) and call_name.partition(".")[2].isidentifier()
        ):
            if call_name == "self.init" and graph.nodes[source_id].name == "init":
                # Delegation needs the argument labels collected from the call site.
                attributes = (("swift_type_call", call_name),)
                confidence = EdgeConfidence.UNCERTAIN
            else:
                attributes = (("swift_self_method", call_name.partition(".")[2]),)
            if _self_binding_blocked(call_node):
                attributes += (("binding_blocked", True),)
                confidence = EdgeConfidence.UNCERTAIN
        edge = CodeEdge(
            source_id=source_id,
            target_id=call_name,
            kind=EdgeKind.CALLS,
            confidence=confidence,
            location=location,
            attributes=attributes,
        )
        if not attributes and "." in call_name:
            edge = guard_type_receiver(edge, call_node, graph)
        graph.edges.append(guard_call(edge, call_node, graph=graph))


def _extract_import(node: Node, graph: CodeGraph) -> None:
    """Extract `import Foo` declarations."""
    for child in node.children:
        if child.type == "identifier":
            dep = node_text(child)
            if dep and dep not in graph.dependencies:
                graph.dependencies.append(dep)


def _merge_extensions(graph: CodeGraph) -> None:
    """Move extensions in owner dependency order, resolving previously moved types."""
    types, children = _extension_indexes(graph)
    moved: dict[str, str] = {}
    removed = set()
    reserved = set(graph.nodes)
    extensions = sorted(
        (
            unit
            for unit in graph.nodes.values()
            if "swift_extension_target" in dict(unit.attributes)
        ),
        key=lambda unit: str(dict(unit.attributes)["swift_extension_target"]).count("."),
    )
    for extension in extensions:
        owner = _extension_owner(extension, types)
        if owner is not None:
            _extension_moves(
                extension.id,
                moved.get(owner, owner),
                graph,
                children=children,
                reserved=reserved,
                moved=moved,
            )
            removed.add(extension.id)
    _apply_extension_moves(graph, moved, removed)


def _extension_indexes(graph: CodeGraph) -> tuple[dict[str, list[CodeUnit]], dict[str, list[str]]]:
    types: dict[str, list[CodeUnit]] = {}
    children: dict[str, list[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind in {NodeKind.CLASS, NodeKind.STRUCT, NodeKind.INTERFACE, NodeKind.ENUM}:
            # A file-level extension of Result cannot name PathMonitor.Result.
            qualified = unit.id.split(":", 1)[-1]
            types.setdefault(qualified, []).append(unit)
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS:
            children.setdefault(edge.source_id, []).append(edge.target_id)
    return types, children


def _extension_owner(extension: CodeUnit, types: dict[str, list[CodeUnit]]) -> str | None:
    target = dict(extension.attributes).get("swift_extension_target")
    candidates = types.get(str(target), [])
    local = [unit for unit in candidates if unit.location.file_path == extension.location.file_path]
    candidates = local or candidates
    return candidates[0].id if len(candidates) == 1 else None


def _apply_extension_moves(graph: CodeGraph, moved: dict[str, str], removed: set[str]) -> None:
    if not moved:
        return
    graph.nodes = {
        moved.get(ident, ident): replace(unit, id=moved[ident]) if ident in moved else unit
        for ident, unit in graph.nodes.items()
        if ident not in removed
    }
    graph.error_evidence = {
        moved.get(ident, ident): facts
        for ident, facts in graph.error_evidence.items()
        if ident not in removed
    }
    graph.edges[:] = [
        replace(
            e,
            source_id=moved.get(e.source_id, e.source_id),
            target_id=moved.get(e.target_id, e.target_id),
        )
        for e in graph.edges
        if not (e.kind == EdgeKind.CONTAINS and e.target_id in removed)
    ]
    # Directory merges happen after each file's call sites were collected.
    # An overload suffix can change the site ID as well as the caller ID.
    for site in tuple(graph.call_sites.values()):
        if site.caller_id in moved:
            del graph.call_sites[site.id]
            graph.add_call_site(replace(site, caller_id=moved[site.caller_id]))


def _extension_moves(
    extension: str,
    owner: str,
    graph: CodeGraph,
    *,
    children: dict[str, list[str]],
    reserved: set[str],
    moved: dict[str, str],
) -> None:
    moved[extension] = owner
    pending = [extension]
    while pending:
        parent = pending.pop()
        for ident in children.get(parent, ()):
            if ident not in graph.nodes or ident in moved:
                continue
            destination = moved[parent] + ident[len(parent) :]
            if destination in reserved:
                location = graph.nodes[ident].location
                positioned = f"{destination}@{location.start_line}_{location.start_col or 0}"
                destination = positioned
                # Separate extension files can declare overloads at the same position.
                index = 2
                while destination in reserved:
                    destination = f"{positioned}_{index}"
                    index += 1
            reserved.add(destination)
            moved[ident] = destination
            pending.append(ident)


def _is_defer_call(node: Node) -> bool:
    """The grammar represents reserved defer statements as trailing closures."""
    return (
        node.type == "call_expression"
        and bool(node.named_children)
        and node.named_children[0].type == "simple_identifier"
        and node_text(node.named_children[0]) == "defer"
    )


def _is_defer_body(node: Node) -> bool:
    suffix = node.parent
    return (
        node.type == "lambda_literal"
        and suffix is not None
        and suffix.type == "call_suffix"
        and suffix.parent is not None
        and _is_defer_call(suffix.parent)
    )


def _bind_self_calls(graph: CodeGraph) -> None:
    """Resolve a unique method on the nearest lexical self type."""
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    methods: dict[tuple[str, str], list[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind == NodeKind.METHOD and unit.id in owners:
            methods.setdefault((owners[unit.id], unit.name), []).append(unit.id)
    for index, edge in enumerate(graph.edges):
        attributes = dict(edge.attributes)
        name = attributes.get("swift_self_method")
        if (
            edge.kind != EdgeKind.CALLS
            or not isinstance(name, str)
            or attributes.get("binding_blocked")
        ):
            continue
        owner = owners.get(edge.source_id, "")
        seen: set[str] = set()
        while owner in graph.nodes and owner not in seen:
            seen.add(owner)
            if graph.nodes[owner].kind in {
                NodeKind.CLASS,
                NodeKind.STRUCT,
                NodeKind.ENUM,
                NodeKind.INTERFACE,
            }:
                candidates = methods.get((owner, name), [])
                if len(candidates) == 1:
                    graph.edges[index] = replace(
                        edge, target_id=candidates[0], confidence=EdgeConfidence.INFERRED
                    )
                elif len(candidates) > 1:
                    # A later extension can overload a formerly unique method.
                    graph.edges[index] = replace(
                        edge,
                        target_id=f"{owner}.{name}@overload",
                        confidence=EdgeConfidence.UNCERTAIN,
                    )
                break
            owner = owners.get(owner, "")


def _self_binding_blocked(call: Node) -> bool:
    """Do not infer lexical self across capture rebinding or syntax recovery."""
    ancestor = call.parent
    while ancestor is not None and ancestor.type != "class_declaration":
        if (
            ancestor.type in {"lambda_literal", "function_declaration", "init_declaration"}
            and ancestor.has_error
        ):
            return True
        captures = ancestor.child_by_field_name("captures")
        if captures is not None:
            for item in captures.named_children:
                name = item.child_by_field_name("name")
                if (
                    name is not None
                    and node_text(name) == "self"
                    and item.child_by_field_name("value") is not None
                ):
                    return True
        ancestor = ancestor.parent
    return False
