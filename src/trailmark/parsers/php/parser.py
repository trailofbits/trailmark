"""PHP language parser using tree-sitter."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    NodeOrigin,
    Parameter,
    TypeRef,
)
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    compute_complexity,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._nesting import bounded_nesting
from trailmark.parsers._php_linking import link_php_calls
from trailmark.parsers._php_names import PHP_SUFFIXES, PhpNames, literal_method
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.php._callables import (
    acquisition_form,
    inline_callable,
    pipe_target,
    unwrap_callable,
)
from trailmark.parsers.php._includes import INCLUDE_NODES, include_attributes
from trailmark.parsers.php._syntax import parse_php

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "for_statement",
        "foreach_statement",
        "while_statement",
        "do_statement",
        "switch_case",
        "catch_clause",
    }
)

_THROW_TYPES = frozenset({"throw_expression"})

_CALL_TYPES = INCLUDE_NODES | frozenset(
    {
        "function_call_expression",
        "member_call_expression",
        "nullsafe_member_call_expression",
        "scoped_call_expression",
    }
)
_CALLABLE_TYPES = frozenset(
    {
        "function_definition",
        "method_declaration",
        "anonymous_function",
        "arrow_function",
        "class_declaration",
        "interface_declaration",
        "trait_declaration",
        "enum_declaration",
    }
)

_NAME_TYPES = frozenset({"name", "qualified_name", "relative_name"})

_NAMESPACE: ContextVar[str] = ContextVar("_PHP_NAMESPACE", default="")
_NAMES: ContextVar[PhpNames] = ContextVar("_PHP_NAMES")

_CLASS_LIKE_TYPES = frozenset({"class_declaration", "interface_declaration", "trait_declaration"})

_NODE_KIND_MAP = {
    "class_declaration": NodeKind.CLASS,
    "interface_declaration": NodeKind.INTERFACE,
    "trait_declaration": NodeKind.TRAIT,
}


class PHPParser:
    """Parses PHP source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "php"

    def __init__(self) -> None:
        self._parser = Parser(get_language("php"))

    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single PHP file into a CodeGraph."""
        source = Path(file_path).read_bytes()
        tree = parse_php(self._parser, source)
        graph = CodeGraph(
            language="php",
            root_path=file_path,
            source_digests={file_path: sha256(source).hexdigest()},
        )
        module_id = module_id_from_path(file_path)
        _visit_module(tree.root_node, file_path, module_id, graph)
        link_php_calls(graph)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse PHP scripts and mixed PHP/HTML templates under dir_path."""
        return parse_directory(
            self.parse_file,
            "php",
            dir_path,
            PHP_SUFFIXES,
        )


def _visit_module(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Walk the top-level of a PHP module, extracting nodes."""
    add_module_node(root, file_path, module_id, graph)
    names = PhpNames(root)
    graph.dependencies.extend(names.dependencies)
    token = _NAMES.set(names)
    try:
        _walk_children(root, file_path, module_id, graph)
        _extract_script(root, file_path, module_id, graph)
    finally:
        _NAMES.reset(token)


def _extract_script(root: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    """Retain executable file bodies without attributing nested functions' calls to them."""
    template = Path(file_path).suffix.lower() == ".phtml"
    statements = [
        node
        for node in walk_owned(root, root_is_owner=False, boundaries=_CALLABLE_TYPES)
        if (
            node.type.endswith("_statement")
            and node.type not in {"compound_statement", "declare_statement", "empty_statement"}
        )
        or node.type == "text"
        and node_text(node).strip()
    ]
    if not statements and not template:
        return
    branches: list[BranchInfo] = []
    exceptions: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    _collect_php_body_info(root, file_path, branches, exceptions, calls)
    name = "<template>" if template else "<script>"
    identifier = f"{module_id}:{name}"
    graph.nodes[identifier] = CodeUnit(
        identifier,
        name,
        NodeKind.FUNCTION,
        make_location(root, file_path),
        origin=NodeOrigin.SYNTHETIC,
        attributes=(("php_execution_kind", "template" if template else "script"),),
        branches=tuple(branches),
        exception_types=tuple(exceptions),
        cyclomatic_complexity=compute_complexity(branches),
    )
    add_contains_edge(graph, module_id, identifier)
    for call, site in calls:
        token = _NAMESPACE.set(_NAMES.get().at(site).name)
        try:
            _add_call_edges(
                [(call, site)], identifier, module_id, None, file_path=file_path, graph=graph
            )
        finally:
            _NAMESPACE.reset(token)


def _walk_children(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Recursively walk children to find top-level definitions."""
    names = _NAMES.get()
    for child in node.children:
        token = _NAMESPACE.set(names.at(child).name)
        try:
            _visit_statement(child, file_path, module_id, graph)
        finally:
            _NAMESPACE.reset(token)


def _visit_statement(child: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    if child.type == "program":
        _walk_children(child, file_path, module_id, graph)
    elif child.type == "namespace_definition":
        _extract_namespace(
            child,
            file_path,
            module_id,
            graph,
        )
    elif child.type in _CLASS_LIKE_TYPES:
        _extract_class(child, file_path, module_id, graph)
    elif child.type == "function_definition":
        _extract_function(
            child,
            file_path,
            module_id,
            None,
            graph,
        )
    elif child.type in {"anonymous_function", "arrow_function"}:
        _extract_function(
            child,
            file_path,
            module_id,
            None,
            graph,
            name_override=f"$lambda@{child.start_point.row + 1}_{child.start_point.column}",
        )
    elif child.type != "namespace_use_declaration":
        _walk_children(child, file_path, module_id, graph)


def _extract_namespace(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a namespace definition node."""
    name_node = node.child_by_field_name("name")
    ns_name = node_text(name_node) if name_node is not None else ""
    ns_id = _namespace_owner(node, module_id)
    location = make_location(node, file_path)

    ns_unit = CodeUnit(
        id=ns_id,
        name=ns_name,
        kind=NodeKind.NAMESPACE,
        location=location,
    )
    if ns_name:
        graph.nodes[ns_id] = ns_unit
        add_contains_edge(graph, module_id, ns_id)

    body = node.child_by_field_name("body")
    if body is not None:
        _walk_children(body, file_path, module_id, graph)


def _declare(graph: CodeGraph, owner: str, unit: CodeUnit) -> None:
    # Conditional definitions can share an ID. Functions and classes have
    # separate lookup rules, so only repeated declarations of the same kind count.
    previous = graph.nodes.get(unit.id)
    if previous and previous.kind == unit.kind:
        unit = replace(unit, attributes=(*unit.attributes, ("php_duplicate", True)))
    graph.nodes[unit.id] = unit
    add_contains_edge(graph, owner, unit.id)


@bounded_nesting
def _extract_class(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a class, interface, or trait definition."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    class_name = node_text(name_node)
    class_id = _php_reference_id(node, module_id, class_name)
    kind = _NODE_KIND_MAP.get(node.type, NodeKind.CLASS)
    location = make_location(node, file_path)

    class_unit = CodeUnit(
        id=class_id,
        name=class_name,
        kind=kind,
        location=location,
        docstring=_extract_docstring(node),
    )
    _declare(graph, _namespace_owner(node, module_id), class_unit)

    _extract_bases(node, class_id, module_id, graph)
    _visit_class_body(node, file_path, module_id, class_id, graph)


def _extract_bases(node: Node, class_id: str, module_id: str, graph: CodeGraph) -> None:
    """Keep the qualified PHP type name for linking after the directory merge."""
    kinds = {"base_clause": EdgeKind.INHERITS, "class_interface_clause": EdgeKind.IMPLEMENTS}
    for clause in node.named_children:
        if clause.type not in kinds:
            continue
        for name in clause.named_children:
            if name.type not in _NAME_TYPES:
                continue
            symbol = _NAMES.get().class_name(node_text(name), name).replace("\\", ".")
            graph.edges.append(
                CodeEdge(
                    source_id=class_id,
                    target_id=f"{module_id}:{symbol}",
                    kind=kinds[clause.type],
                    confidence=EdgeConfidence.INFERRED,
                    location=make_location(name, graph.root_path),
                    # Block the shared linker from guessing by a bare type name.
                    attributes=(("exact_target", True), ("php_type_target", symbol)),
                )
            )


def _visit_class_body(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str,
    graph: CodeGraph,
) -> None:
    """Visit class body to extract methods."""
    body = node.child_by_field_name("body")
    if body is None:
        return
    for child in body.children:
        if child.type == "method_declaration":
            _extract_function(
                child,
                file_path,
                module_id,
                class_id,
                graph,
            )


@bounded_nesting
def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str | None,
    graph: CodeGraph,
    *,
    name_override: str | None = None,
    owner_id: str | None = None,
) -> None:
    """Extract a function or method definition."""
    name_node = node.child_by_field_name("name")
    if name_node is None and name_override is None:
        return
    func_name = name_override or (node_text(name_node) if name_node is not None else "")

    if owner_id is not None:
        func_id = f"{owner_id}.{func_name}"
        kind = NodeKind.FUNCTION
        container_id = owner_id
    elif class_id is not None:
        func_id = f"{class_id}.{func_name}"
        kind = NodeKind.METHOD
        container_id = class_id
    else:
        func_id = _php_reference_id(node, module_id, func_name)
        kind = NodeKind.FUNCTION
        container_id = _namespace_owner(node, module_id)

    unit, calls, body = _function_unit(
        node, file_path, func_id=func_id, func_name=func_name, kind=kind
    )
    _declare(graph, container_id, unit)
    _nested_functions(body, file_path, module_id, func_id, graph, class_id=class_id)

    _add_call_edges(
        calls,
        func_id,
        module_id,
        class_id,
        file_path=file_path,
        graph=graph,
    )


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
    body = node.child_by_field_name("body")

    branches: list[BranchInfo] = []
    exception_types: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []

    if body is not None:
        _collect_php_body_info(
            body,
            file_path,
            branches,
            exception_types,
            calls,
        )

    complexity = compute_complexity(branches)
    location = make_location(node, file_path)

    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=kind,
        location=location,
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        docstring=_extract_docstring(node),
        attributes=_method_attributes(node, kind),
    )
    return unit, calls, body


def _method_attributes(node: Node, kind: NodeKind) -> tuple[tuple[str, str | bool], ...]:
    """Record declaration modifiers without inferring external reachability."""
    if node.type in {"anonymous_function", "arrow_function"}:
        return (
            ("php_closure", True),
            ("php_static", node.child_by_field_name("static_modifier") is not None),
        )
    if kind != NodeKind.METHOD:
        return ()
    modifier = next(
        (child for child in node.named_children if child.type == "visibility_modifier"), None
    )
    attrs: list[tuple[str, str | bool]] = [
        ("php_visibility", node_text(modifier).casefold() if modifier is not None else "public")
    ]
    if any(child.type == "static_modifier" for child in node.named_children):
        attrs.append(("php_static", True))
    if any(child.type == "abstract_modifier" for child in node.named_children):
        attrs.append(("php_abstract", True))
    return tuple(attrs)


def _nested_functions(
    body: Node | None,
    file_path: str,
    module_id: str,
    func_id: str,
    graph: CodeGraph,
    *,
    class_id: str | None,
) -> None:
    if body is not None:
        for nested in walk_owned(body, root_is_owner=False, boundaries=_CALLABLE_TYPES):
            if nested.type in {"function_definition", "anonymous_function", "arrow_function"}:
                name = nested.child_by_field_name("name")
                _extract_function(
                    nested,
                    file_path,
                    module_id,
                    class_id,
                    graph,
                    owner_id=func_id,
                    name_override=node_text(name)
                    if name is not None
                    else f"$lambda@{nested.start_point.row + 1}_{nested.start_point.column}",
                )


def _add_call_edges(
    calls: list[tuple[str, Node]],
    func_id: str,
    module_id: str,
    class_id: str | None,
    *,
    file_path: str,
    graph: CodeGraph,
) -> None:
    """Add located PHP targets without mixing namespace and receiver policies."""
    for name, site in calls:
        if site.type == "scoped_call_expression":
            target, confidence, attributes = _php_scoped_target(
                name, site, module_id, class_id, graph
            )
        else:
            target, confidence = _php_call_target(name, site, module_id, class_id)
            attributes = (
                include_attributes(site, file_path)
                if site.type in INCLUDE_NODES
                else _php_call_attributes(name, site)
            )
        if site.type in {"anonymous_function", "arrow_function"}:
            nested = f"{func_id}.{name}"
            if nested in graph.nodes:
                target = nested
        graph.edges.append(
            CodeEdge(
                source_id=func_id,
                target_id=target,
                kind=EdgeKind.CALLS,
                confidence=confidence,
                location=make_location(site, file_path),
                attributes=attributes,
            )
        )


def _php_call_attributes(name: str, site: Node) -> tuple[tuple[str, str | bool], ...]:
    piped = pipe_target(site)
    if piped is not None:
        return (("php_callable_expression", node_text(piped)), ("php_callable_invocation", "pipe"))
    if site.type != "function_call_expression" or name.startswith("$"):
        return ()
    qualified, fallback = _NAMES.get().function_name(name, site)
    return (
        ("php_function_target", qualified.replace("\\", ".")),
        ("php_global_fallback", fallback),
    )


def _php_call_target(
    name: str,
    site: Node,
    module: str,
    owner: str | None,
) -> tuple[str, EdgeConfidence]:
    if pipe_target(site) is not None:
        return f"{module}:{name}", EdgeConfidence.UNCERTAIN
    if site.type in {"anonymous_function", "arrow_function"}:
        return _php_reference_id(site, module, name), EdgeConfidence.CERTAIN
    if site.type in INCLUDE_NODES:
        return f"{module}:{name}", EdgeConfidence.UNCERTAIN
    if site.type == "function_call_expression" and not name.startswith("$"):
        return _php_reference_id(site, module, name), _call_confidence(name)
    if site.type in {
        "member_call_expression",
        "nullsafe_member_call_expression",
    } and not literal_method(site):
        return name, EdgeConfidence.UNCERTAIN
    return _resolve_call_target(name, module, owner), _call_confidence(name)


def _php_scoped_target(
    name: str,
    site: Node,
    module: str,
    owner: str | None,
    graph: CodeGraph,
) -> tuple[str, EdgeConfidence, tuple[tuple[str, str], ...]]:
    receiver = site.child_by_field_name("scope")
    if receiver is None or not literal_method(site):
        return name, EdgeConfidence.UNCERTAIN, ()
    scope, _, method = name.partition("::")
    if receiver.type in _NAME_TYPES:
        qualified = _NAMES.get().class_name(scope, site).replace("\\", ".")
        symbol = f"{qualified}.{method}"
        return f"{module}:{symbol}", EdgeConfidence.INFERRED, (("php_static_target", symbol),)
    if receiver.type == "relative_scope" and owner is not None:
        if scope.lower() == "self":
            symbol = f"{owner.rsplit(':', 1)[-1]}.{method}"
            return f"{owner}.{method}", EdgeConfidence.CERTAIN, (("php_self_target", symbol),)
        if scope.lower() == "parent":
            bases = [
                e.target_id
                for e in graph.edges
                if e.source_id == owner and e.kind == EdgeKind.INHERITS
            ]
            if len(bases) == 1:
                symbol = f"{bases[0].rsplit(':', 1)[-1]}.{method}"
                return (
                    f"{module}:{symbol}",
                    EdgeConfidence.INFERRED,
                    (("php_parent_target", symbol),),
                )
    return name, EdgeConfidence.UNCERTAIN, ()


def _call_confidence(call_name: str) -> EdgeConfidence:
    """Determine confidence for a PHP call."""
    if "->" in call_name or "::" in call_name:
        return EdgeConfidence.INFERRED
    if call_name.startswith("$"):
        return EdgeConfidence.UNCERTAIN
    return EdgeConfidence.CERTAIN


def _collect_php_body_info(
    body: Node,
    file_path: str,
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
) -> None:
    """Collect branches, exceptions, and calls from a PHP body."""
    _visit_php_body_node(
        body,
        file_path,
        branches,
        exception_types,
        calls,
    )


def _visit_php_body_node(
    node: Node,
    file_path: str,
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
) -> None:
    """Visit a single node in a PHP function body."""
    if node.type in _CALLABLE_TYPES:
        return
    if node.type in _BRANCH_NODE_TYPES:
        condition = _extract_condition_text(node)
        branches.append(
            BranchInfo(
                location=make_location(node, file_path),
                condition=condition,
            )
        )

    if node.type in _THROW_TYPES:
        _collect_throw_type(node, exception_types)

    piped = pipe_target(node)
    if piped is not None:
        if inline_callable(piped):
            calls.append((_callable_name(piped), piped))
        else:
            calls.append((f"$pipe@{node.start_point.row + 1}_{node.start_point.column}", node))
    if node.type in _CALL_TYPES and acquisition_form(node) is None:
        function = node.child_by_field_name("function")
        operand = unwrap_callable(function) if function is not None else None
        if operand is not None and inline_callable(operand):
            calls.append((_callable_name(operand), operand))
        else:
            call_name = _extract_php_call_name(node)
            if call_name:
                calls.append((call_name, node))

    for child in node.children:
        _visit_php_body_node(
            child,
            file_path,
            branches,
            exception_types,
            calls,
        )


def _callable_name(node: Node) -> str:
    if node.type in {"anonymous_function", "arrow_function"}:
        return f"$lambda@{node.start_point.row + 1}_{node.start_point.column}"
    return _extract_php_call_name(node)


def _extract_condition_text(node: Node) -> str:
    """Extract the condition expression from a branch node."""
    condition = node.child_by_field_name("condition")
    if condition is not None:
        return node_text(condition)
    return node.type


def _collect_throw_type(
    node: Node,
    exception_types: list[TypeRef],
) -> None:
    """Extract the exception type from a throw expression."""
    for child in node.children:
        if child.type == "object_creation_expression":
            for sub in child.children:
                if sub.type == "name":
                    exception_types.append(TypeRef(name=node_text(sub)))
                    return


def _extract_php_call_name(node: Node) -> str:
    """Extract the function/method name from a PHP call node."""
    if node.type in INCLUDE_NODES:
        return f"$include@{node.start_point.row + 1}_{node.start_point.column}"
    if node.type == "function_call_expression":
        func = node.child_by_field_name("function")
        if func is not None:
            return node_text(func)
    elif node.type in {"member_call_expression", "nullsafe_member_call_expression"}:
        name = node.child_by_field_name("name")
        obj = node.child_by_field_name("object")
        if name is not None and obj is not None:
            return f"{node_text(obj)}->{node_text(name)}"
        if name is not None:
            return node_text(name)
    elif node.type == "scoped_call_expression":
        scope = node.child_by_field_name("scope")
        name = node.child_by_field_name("name")
        if scope is not None and name is not None:
            return f"{node_text(scope)}::{node_text(name)}"
    return ""


def _extract_parameters(node: Node) -> list[Parameter]:
    """Extract parameters from a PHP function/method definition."""
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
        return []

    params: list[Parameter] = []
    for child in params_node.children:
        if child.type == "simple_parameter":
            param = _parse_simple_parameter(child)
            if param is not None:
                params.append(param)
    return params


def _parse_simple_parameter(node: Node) -> Parameter | None:
    """Parse a single simple_parameter node into a Parameter."""
    name = ""
    type_ref = None
    default = None

    for child in node.children:
        if child.type == "variable_name":
            raw = node_text(child)
            name = raw.lstrip("$")
        elif child.type in (
            "named_type",
            "union_type",
            "optional_type",
            "primitive_type",
        ):
            type_ref = TypeRef(name=node_text(child))
        elif child.type == "=":
            continue
        elif name and child.type not in ("variable_name", ","):
            default = node_text(child)

    if not name:
        return None
    return Parameter(name=name, type_ref=type_ref, default=default)


def _extract_return_type(node: Node) -> TypeRef | None:
    """Extract return type from a PHP function/method definition."""
    for child in node.children:
        if child.type == ":":
            idx = node.children.index(child)
            if idx + 1 < len(node.children):
                ret = node.children[idx + 1]
                if ret.type in (
                    "named_type",
                    "union_type",
                    "optional_type",
                    "primitive_type",
                ):
                    return TypeRef(name=node_text(ret))
    return_type = node.child_by_field_name("return_type")
    if return_type is not None:
        return TypeRef(name=node_text(return_type))
    return None


def _extract_docstring(node: Node) -> str | None:
    """Extract PHPDoc comment preceding a definition."""
    prev = node.prev_named_sibling
    if prev is not None and prev.type == "comment":
        text = node_text(prev)
        if text.startswith("/**"):
            return _clean_phpdoc(text)
    return None


def _clean_phpdoc(text: str) -> str:
    """Strip PHPDoc delimiters and leading asterisks."""
    text = text.strip()
    if text.startswith("/**"):
        text = text[3:]
    if text.endswith("*/"):
        text = text[:-2]
    lines = []
    for line in text.split("\n"):
        cleaned = line.strip().lstrip("* ").strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _resolve_call_target(
    call_name: str,
    module_id: str,
    class_id: str | None,
) -> str:
    """Resolve a call name to a target node ID (best effort)."""
    if call_name.startswith("$this->") and class_id is not None:
        method_name = call_name[7:]
        return f"{class_id}.{method_name}"
    if "->" not in call_name and "::" not in call_name:
        return f"{module_id}:{call_name}"
    return call_name


def _namespace_owner(node: Node, module: str) -> str:
    namespace = _NAMESPACE.get()
    if not namespace:
        return module
    names = _NAMES.get(None)
    # PHP identifiers cannot contain '#'. Preserve the declaration ID in either order.
    suffix = "#namespace" if names and namespace in names.namespace_collisions else ""
    return f"{module}:{namespace.replace(chr(92), '.')}{suffix}"


def _php_reference_id(node: Node, module: str, name: str) -> str:
    absolute = name.startswith("\\")
    name = name.lstrip("\\").replace("\\", ".")
    namespace = "" if absolute else _NAMESPACE.get().replace("\\", ".")
    return f"{module}:{namespace}.{name}" if namespace else f"{module}:{name}"
