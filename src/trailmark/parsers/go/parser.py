"""Go language parser using tree-sitter."""

from __future__ import annotations

from dataclasses import replace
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
from trailmark.parsers._binding_index import binding_scope, scope_index, syntax_nodes
from trailmark.parsers._bindings import _blocked, guard_call
from trailmark.parsers._callable_syntax import callable_parent, unwrap_callable
from trailmark.parsers._common import (
    _collect_body_node,
    add_contains_edge,
    add_module_node,
    compute_complexity,
    extract_type_parameters,
    link_cross_file_calls,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._declarations import add_callable, add_type, callable_scope
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._go_types import record_package_types, restrict_go_values
from trailmark.parsers._signature_types import link_signature_types
from trailmark.parsers._walk import walk_owned

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "for_statement",
        "expression_switch_statement",
        "type_switch_statement",
        "select_statement",
        "expression_case",
        "type_case",
        "default_case",
        "communication_case",
    }
)

_THROW_TYPES: frozenset[str] = frozenset()

_EXTENSIONS = (".go",)
_RECEIVER_SCOPES = _BRANCH_NODE_TYPES | {"method_declaration", "func_literal", "block"}
_RECEIVER_BINDINGS = (
    ("parameter_declaration", "name"),
    ("variadic_parameter_declaration", "name"),
    ("var_spec", "name"),
    ("const_spec", "name"),
    ("type_spec", "name"),
    ("type_alias", "name"),
    ("short_var_declaration", "left"),
    ("range_clause", "left"),
    ("receive_statement", "left"),
)

_GO_TYPE_NODES = frozenset(
    {
        "type_identifier",
        "pointer_type",
        "slice_type",
        "map_type",
        "array_type",
        "qualified_type",
    }
)


class GoParser:
    """Parses Go source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "go"

    def __init__(self) -> None:
        self._parser = Parser(get_language("go"))

    @binding_scope
    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single Go file into a CodeGraph."""
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="go", root_path=file_path)
        module_id = module_id_from_path(file_path)
        with callable_scope(graph):
            _visit_module(tree.root_node, file_path, module_id, graph)
        package = next(
            (
                node_text(name)
                for clause in tree.root_node.named_children
                if clause.type == "package_clause"
                for name in clause.named_children
                if name.type == "package_identifier"
            ),
            "",
        )
        for ident, unit in graph.nodes.items():
            graph.nodes[ident] = replace(
                unit, attributes=(*unit.attributes, ("go_package", package))
            )
        _link_receiver_owners(graph)
        link_signature_types(tree.root_node, module_id, graph)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        record_package_types(graph, tree.root_node, file_path, package)
        restrict_go_values(graph)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all .go files under dir_path into a merged graph."""
        return parse_directory(
            self.parse_file,
            "go",
            dir_path,
            _EXTENSIONS,
            link_calls=_link_go_calls,
        )


def _link_receiver_owners(graph: CodeGraph) -> None:
    owners: dict[tuple[str, object, str], list[str]] = {}
    method_owners: dict[str, str] = {}
    methods: dict[tuple[str, str], list[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind in {NodeKind.STRUCT, NodeKind.INTERFACE, NodeKind.TYPE}:
            key = (
                str(Path(unit.location.file_path).parent),
                dict(unit.attributes).get("go_package"),
                unit.name,
            )
            owners.setdefault(key, []).append(unit.id)
    for index, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CONTAINS:
            continue
        # The module walk emits parents before callbacks, including nested ones.
        if edge.source_id in method_owners:
            method_owners[edge.target_id] = method_owners[edge.source_id]
            continue
        method = graph.nodes.get(edge.target_id)
        receiver = dict(method.attributes).get("go_receiver") if method else None
        if method is None or not isinstance(receiver, str):
            continue
        key = (
            str(Path(method.location.file_path).parent),
            dict(method.attributes).get("go_package"),
            receiver,
        )
        candidates = owners.get(key, [])
        attributes = tuple((k, v) for k, v in edge.attributes if k != "unresolved_reason")
        if len(candidates) == 1:
            method_owners[method.id] = candidates[0]
            if method.name != "_":
                methods.setdefault((candidates[0], method.name), []).append(method.id)
            graph.edges[index] = replace(
                edge,
                source_id=candidates[0],
                confidence=EdgeConfidence.CERTAIN,
                attributes=attributes,
            )
        else:
            reason = "ambiguous_go_receiver" if candidates else "missing_go_receiver"
            graph.edges[index] = replace(
                edge,
                source_id=f"unresolved.go.receiver:{method.id}" if candidates else edge.source_id,
                confidence=EdgeConfidence.UNCERTAIN,
                attributes=(*attributes, ("unresolved_reason", reason)),
            )
    # Repeat after directory merging: a neighboring file can supply the owner
    # or reveal a duplicate type or method that invalidates a file-local match.
    for index, edge in enumerate(graph.edges):
        raw = dict(edge.attributes).get("go_receiver_call")
        if not isinstance(raw, str):
            continue
        owner = method_owners.get(edge.source_id, "")
        targets = methods.get((owner, raw.rsplit(".", 1)[-1]), [])
        graph.edges[index] = replace(
            edge,
            target_id=targets[0] if len(targets) == 1 else raw,
            confidence=EdgeConfidence.INFERRED if len(targets) == 1 else EdgeConfidence.UNCERTAIN,
        )


def _link_go_calls(graph: CodeGraph) -> None:
    restrict_go_values(graph)
    _link_receiver_owners(graph)
    link_cross_file_calls(graph)


def _visit_module(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Walk the top-level of a module, extracting nodes and edges."""
    add_module_node(root, file_path, module_id, graph)
    for child in root.children:
        _visit_top_level_node(child, file_path, module_id, graph)
    # A callback may be a package-level field initializer, or nested in a
    # registration inside another callback. Process owners before children.
    owners = {
        (u.location.start_line, u.location.start_col): u.id
        for u in graph.nodes.values()
        if u.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    }
    for node in syntax_nodes(root, frozenset({"func_literal"})):
        if not _callback(node):
            continue
        owner = None
        parent = node.parent
        while parent is not None:
            if owner := owners.get((parent.start_point.row + 1, parent.start_point.column)):
                break
            parent = parent.parent
        target = _extract_function(node, file_path, module_id, graph, owner=owner or module_id)
        if target:
            owners[node.start_point.row + 1, node.start_point.column] = target


def _callback(node: Node) -> bool:
    """Keep stored and registered literal bodies separate from their creation."""
    parent = callable_parent(node)
    if parent is None or parent.parent is None:
        return False
    container = parent.parent
    if parent.type == "expression_list":
        if container.type == "return_statement":
            return parent.named_child_count == 1
        return container.type in {"var_spec", "short_var_declaration", "assignment_statement"}
    if parent.type == "literal_element":
        return container.type == "literal_value" or (
            container.type == "keyed_element" and container.child_by_field_name("value") == parent
        )
    if parent.type == "argument_list" and container.type == "call_expression":
        function = container.child_by_field_name("function")
        if function is None:
            return False
        callee = unwrap_callable(function)
        return callee.type == "selector_expression" or (
            callee.type == "identifier" and callee.text == b"append"
        )
    return False


def _visit_top_level_node(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Dispatch a single top-level node."""
    if child.type == "function_declaration":
        _extract_function(child, file_path, module_id, graph)
    elif child.type == "method_declaration":
        _extract_method(child, file_path, module_id, graph)
    elif child.type == "type_declaration":
        _extract_type_declaration(child, file_path, module_id, graph)
    elif child.type == "import_declaration":
        _extract_import(child, graph)


def _extract_type_declaration(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract struct or interface from a type_declaration."""
    for child in node.children:
        if child.type == "type_spec":
            _extract_type_spec(
                child,
                node,
                file_path,
                module_id,
                graph,
            )


def _extract_type_spec(
    spec: Node,
    decl: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a single type_spec (struct or interface)."""
    name_node = spec.child_by_field_name("name")
    type_node = spec.child_by_field_name("type")
    if name_node is None or type_node is None:
        return

    type_name = node_text(name_node)
    type_id = f"{module_id}:{type_name}"
    kind = _kind_from_type_node(type_node)

    docstring = _extract_docstring(decl)
    unit = CodeUnit(
        id=type_id,
        name=type_name,
        kind=kind,
        location=make_location(spec, file_path),
        type_parameters=extract_type_parameters(spec),
        docstring=docstring,
    )
    add_type(graph, unit)
    add_contains_edge(graph, module_id, type_id)


def _kind_from_type_node(type_node: Node) -> NodeKind:
    """Map a Go type node to a NodeKind."""
    if type_node.type == "struct_type":
        return NodeKind.STRUCT
    if type_node.type == "interface_type":
        return NodeKind.INTERFACE
    return NodeKind.TYPE


def _add_callable(graph: CodeGraph, unit: CodeUnit) -> str:
    """Only blanks and package initializers can repeat within a Go scope."""
    if unit.name == "_" or (unit.kind == NodeKind.FUNCTION and unit.name == "init"):
        return add_callable(graph, unit)
    graph.nodes[unit.id] = unit
    return unit.id


def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    owner: str | None = None,
) -> str | None:
    """Extract a standalone function declaration or a positioned callback."""
    name_node = node.child_by_field_name("name")
    if owner is not None:
        func_name = f"$lambda@{node.start_point.row + 1}_{node.start_point.column}"
    elif name_node is not None:
        func_name = node_text(name_node)
    else:
        return None
    owner = owner or module_id
    func_id = f"{owner}:{func_name}" if owner == module_id else f"{owner}.{func_name}"

    params = _extract_parameters(node)
    return_type = _extract_return_type(node)
    body = node.child_by_field_name("body")

    branches, exception_types, calls = _collect_func_body(
        body,
        file_path,
    )
    complexity = compute_complexity(branches)
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=NodeKind.FUNCTION,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        type_parameters=extract_type_parameters(node),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        docstring=docstring,
    )
    func_id = _add_callable(graph, unit)
    add_contains_edge(graph, owner, func_id)

    _add_call_edges(calls, func_id, module_id, file_path, graph)
    return func_id


def _extract_method(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a method declaration (has a receiver)."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    method_name = node_text(name_node)
    receiver_type = _extract_receiver_type(node)

    type_id = f"{module_id}:{receiver_type}" if receiver_type else module_id
    method_id = f"{type_id}.{method_name}"

    params = _extract_parameters(node)
    return_type = _extract_return_type(node)
    body = node.child_by_field_name("body")

    branches, exception_types, calls = _collect_func_body(
        body,
        file_path,
    )
    complexity = compute_complexity(branches)
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=method_id,
        name=method_name,
        kind=NodeKind.METHOD,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        type_parameters=extract_type_parameters(node),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        docstring=docstring,
        attributes=(("go_receiver", receiver_type),),
    )
    method_id = _add_callable(graph, unit)
    add_contains_edge(graph, type_id, method_id)

    _add_call_edges(calls, method_id, module_id, file_path, graph)


def _extract_receiver_type(node: Node) -> str:
    """Extract the receiver type name from a method declaration."""
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    return _find_type_identifier(receiver)


def _find_type_identifier(node: Node) -> str:
    """Recursively find a type_identifier in a receiver node."""
    if node.type == "type_identifier":
        return node_text(node)
    for child in node.children:
        result = _find_type_identifier(child)
        if result:
            return result
    return ""


def _collect_func_body(
    body: Node | None,
    file_path: str,
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    """Collect branches, exceptions, and calls from a function body."""
    branches: list[BranchInfo] = []
    exception_types: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    if body is not None:
        pending = [body]
        while pending:
            expression = pending.pop()
            if expression.type == "func_literal" and _callback(expression):
                continue
            pending.extend(reversed(expression.named_children))
            _collect_body_node(
                expression,
                file_path,
                _BRANCH_NODE_TYPES,
                "call_expression",
                _THROW_TYPES,
                branches,
                exception_types,
                calls,
            )
            if expression.type != "type_conversion_expression":
                continue
            type_node = expression.child_by_field_name("type")
            if type_node is not None and type_node.type == "generic_type":
                name_node = type_node.child_by_field_name("type")
                if name_node is not None:
                    name = node_text(name_node)
                    root = expression
                    while root.parent is not None:
                        root = root.parent
                    types = {
                        node_text(type_name)
                        for item in walk_owned(
                            root,
                            boundaries=frozenset({"function_declaration", "method_declaration"}),
                        )
                        if item.type == "type_spec"
                        and (type_name := item.child_by_field_name("name")) is not None
                    }
                    if name not in types:
                        calls.append((name, expression))
    return branches, exception_types, calls


def _extract_parameters(node: Node) -> list[Parameter]:
    """Extract parameters from a function/method declaration."""
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
        return []
    params: list[Parameter] = []
    for child in params_node.children:
        if child.type in {"parameter_declaration", "variadic_parameter_declaration"}:
            _extract_single_param(child, params)
    return params


def _extract_single_param(
    decl: Node,
    params: list[Parameter],
) -> None:
    """Extract name and type from a parameter_declaration."""
    type_node = decl.child_by_field_name("type")
    names = decl.children_by_field_name("name")
    type_text = node_text(type_node) if type_node is not None else ""
    if decl.type == "variadic_parameter_declaration":
        type_text = "..." + type_text
    for name in names or [None]:
        params.append(
            Parameter(
                name=node_text(name) if name is not None else f"$arg{len(params)}",
                type_ref=TypeRef(type_text) if type_text else None,
            )
        )


def _extract_return_type(node: Node) -> TypeRef | None:
    """Extract the return type from a function declaration."""
    result = node.child_by_field_name("result")
    if result is None:
        return None
    if result.type == "parameter_list":
        return TypeRef(name=node_text(result))
    return TypeRef(name=node_text(result))


def _extract_docstring(node: Node) -> str | None:
    """Extract a doc comment immediately preceding the node."""
    prev = node.prev_named_sibling
    if prev is not None and prev.type == "comment":
        text = node_text(prev)
        return _clean_go_comment(text)
    return None


def _clean_go_comment(text: str) -> str:
    """Strip comment markers from a Go comment."""
    if text.startswith("//"):
        return text[2:].strip()
    if text.startswith("/*") and text.endswith("*/"):
        return text[2:-2].strip()
    return text.strip()


def _uses_receiver(call: Node) -> bool:
    """Require a selector bound to the enclosing method's receiver, even in a closure."""
    selector = call.child_by_field_name("function")
    if selector is None or selector.type != "selector_expression":
        return False
    operand = selector.child_by_field_name("operand")
    if operand is None or operand.type != "identifier" or operand.text == b"_":
        return False
    index = scope_index(call, _RECEIVER_SCOPES, _RECEIVER_BINDINGS)
    binding = index.declaration(operand, node_text(operand), ordered=True)
    if binding is None:
        return False
    # A type-switch alias is declared separately in each case body.
    parent = call.parent
    while parent is not None and parent.type != "method_declaration":
        if parent.type == "type_switch_statement":
            alias = parent.child_by_field_name("alias")
            if alias and any(child.text == operand.text for child in alias.named_children):
                return False
        parent = parent.parent
    return (
        parent is not None
        and not parent.has_error
        and parent.child_by_field_name("receiver") == binding.parent
    )


def _add_call_edges(
    calls: list[tuple[str, Node]],
    source_id: str,
    module_id: str,
    file_path: str,
    graph: CodeGraph,
) -> None:
    """Add CALLS edges for all collected call expressions."""
    for call_name, call_node in calls:
        target_id = _resolve_call_target(call_name, module_id)
        direct = _uses_receiver(call_node)
        confidence = _call_confidence(call_name)
        edge = CodeEdge(
            source_id=source_id,
            target_id=target_id,
            kind=EdgeKind.CALLS,
            confidence=confidence,
            location=make_location(call_node, file_path),
            attributes=(("go_receiver_call", call_name),) if direct else (),
        )
        # Neither name introduces a package binding. A bare init() can
        # only refer to a local value, even if a single initializer exists.
        graph.edges.append(
            _blocked(edge, call_name)
            if call_name in {"init", "_"}
            else guard_call(edge, call_node, graph=graph)
        )


def _call_confidence(call_name: str) -> EdgeConfidence:
    """Determine confidence for a Go call expression."""
    if "." in call_name:
        return EdgeConfidence.INFERRED
    return EdgeConfidence.CERTAIN


def _resolve_call_target(
    call_name: str,
    module_id: str,
) -> str:
    """Resolve a call name to a target node ID."""
    if "." not in call_name:
        return f"{module_id}:{call_name}"
    return call_name


def _extract_import(node: Node, graph: CodeGraph) -> None:
    """Extract import declarations as dependency info."""
    for child in node.children:
        if child.type == "import_spec":
            _extract_import_spec(child, graph)
        elif child.type == "import_spec_list":
            for spec in child.children:
                if spec.type == "import_spec":
                    _extract_import_spec(spec, graph)


def _extract_import_spec(spec: Node, graph: CodeGraph) -> None:
    """Extract a single import spec path."""
    path_node = spec.child_by_field_name("path")
    if path_node is None:
        return
    raw = node_text(path_node).strip('"')
    dep = raw.split("/")[-1]
    if dep and dep not in graph.dependencies:
        graph.dependencies.append(dep)
