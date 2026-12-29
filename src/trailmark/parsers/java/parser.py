"""Java language parser using tree-sitter."""

from __future__ import annotations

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
    NodeOrigin,
    Parameter,
    TypeRef,
)
from trailmark.parsers._binding_index import binding_scope
from trailmark.parsers._bindings import guard_call
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    compute_complexity,
    extract_type_parameters,
    first_child_by_type,
    link_type_relationships,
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
from trailmark.parsers._jvm import explicit_imports, java_bases
from trailmark.parsers._nesting import bounded_nesting
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.java._records import RecordScope, guard_implicit_methods
from trailmark.parsers.java._resources import JavaCalls

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "for_statement",
        "enhanced_for_statement",
        "while_statement",
        "do_statement",
        "switch_block_statement_group",
        "catch_clause",
        "ternary_expression",
        "conditional_expression",
    }
)

_THROW_TYPES = frozenset({"throw_statement"})

_EXTENSIONS = (".java",)

_CLASS_NODE_KINDS: dict[str, NodeKind] = {
    "class_declaration": NodeKind.CLASS,
    "record_declaration": NodeKind.CLASS,
    "interface_declaration": NodeKind.INTERFACE,
    "enum_declaration": NodeKind.ENUM,
}

_FUNCTION_TYPES = frozenset(
    {"method_declaration", "constructor_declaration"},
)
_BODY_BOUNDARIES = frozenset(
    {"lambda_expression", "class_declaration", "record_declaration", "class_body"}
)


class JavaParser:
    """Parses Java source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "java"

    def __init__(self) -> None:
        self._parser = Parser(get_language("java"))

    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single Java file into a CodeGraph."""
        calls = JavaCalls()
        graph = self._parse_file(calls, file_path)
        calls.link(graph)
        _bind_constructors(graph, calls)
        return graph

    @binding_scope
    def _parse_file(self, calls: JavaCalls, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="java", root_path=file_path)
        module_id = module_id_from_path(file_path)
        with callable_scope(graph):
            _visit_module(tree.root_node, file_path, module_id, graph)
        link_type_relationships(graph)
        bind_lexical_calls(graph)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        guard_implicit_methods(graph)
        calls.collect(graph, tree.root_node, _package_of(graph, module_id))
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all .java files under dir_path into a merged graph."""
        calls = JavaCalls()

        def link(graph: CodeGraph) -> None:
            calls.link(graph)
            _bind_constructors(graph, calls)

        return parse_directory(
            partial(self._parse_file, calls),
            "java",
            dir_path,
            _EXTENSIONS,
            link_calls=link,
        )


def _visit_module(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Walk the top-level of a module, extracting nodes and edges."""
    add_module_node(root, file_path, module_id, graph)
    package = next((c for c in root.named_children if c.type == "package_declaration"), None)
    if package is not None:
        graph.nodes[module_id] = replace(
            graph.nodes[module_id],
            attributes=(
                ("java_package", node_text(package).removeprefix("package").strip(" ;\r\n")),
            ),
        )
    for child in root.children:
        _visit_top_level(child, file_path, module_id, graph)


def _visit_top_level(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Dispatch a single top-level node."""
    if child.type in _CLASS_NODE_KINDS:
        _extract_class(child, file_path, module_id, graph)
    elif child.type in _FUNCTION_TYPES:
        _extract_function(
            child,
            file_path,
            module_id,
            None,
            graph,
        )
    elif child.type == "import_declaration":
        _extract_import(child, graph)


@bounded_nesting
def _extract_class(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    parent_id: str | None = None,
    *,
    name_override: str | None = None,
) -> None:
    """Extract a class, record, interface, or enum declaration."""
    name_node = node.child_by_field_name("name")
    if name_node is None and name_override is None:
        return
    class_name = name_override or (node_text(name_node) if name_node is not None else "")
    class_id = f"{parent_id}.{class_name}" if parent_id else f"{module_id}:{class_name}"
    kind = _CLASS_NODE_KINDS.get(node.type, NodeKind.CLASS)
    location = make_location(node, file_path)
    flags = _modifiers(node)
    record = node.type == "record_declaration"
    if (
        record
        and parent_id is not None
        and graph.nodes[parent_id].kind in {NodeKind.METHOD, NodeKind.FUNCTION}
        and node.parent is not None
    ):
        # Disjoint blocks may each declare a record with the same simple name.
        block = node.parent
        end = block.end_point
        graph._parse_state.java_record_block_ends[location] = (end.row + 1, end.column)  # noqa: SLF001
        if block.parent and block.parent.type not in {
            "method_declaration",
            "constructor_declaration",
            "compact_constructor_declaration",
            "lambda_expression",
        }:
            class_id += f"@{location.start_line}_{location.start_col}"
    inner = (
        kind == NodeKind.CLASS
        and not record
        and parent_id is not None
        and graph.nodes[parent_id].kind in {NodeKind.CLASS, NodeKind.ENUM}
        and "static" not in flags
    )

    servlet = _servlet_namespace(node)
    class_unit = CodeUnit(
        id=class_id,
        name=class_name,
        kind=kind,
        location=location,
        parameters=tuple(_extract_parameters(node)) if record else (),
        type_parameters=extract_type_parameters(
            node, field_name="type_parameters" if record else None
        ),
        docstring=_extract_docstring(node),
        attributes=(("java_servlet_base", servlet is not None),)
        + ((("java_servlet_namespace", servlet),) if servlet else ())
        + ((("java_record", True),) if record else ())
        + ((("java_package_private", True),) if _package_private(node, flags) else ())
        + ((("java_abstract", True),) if "abstract" in flags else ())
        + ((("java_private", True),) if "private" in flags else ())
        + ((("java_protected", True),) if "protected" in flags else ())
        + ((("java_inner", True),) if inner else ()),
    )
    add_type(graph, class_unit)
    add_contains_edge(graph, parent_id or module_id, class_id)

    _extract_inheritance(node, class_id, module_id, graph)
    _visit_class_body(node, file_path, module_id, class_id, graph)


def _visit_class_body(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str,
    graph: CodeGraph,
) -> None:
    """Visit children of a class body."""
    body = node.child_by_field_name("body") or next(
        (c for c in node.named_children if c.type == "class_body"), None
    )
    if body is None:
        return
    children = list(reversed(body.children))
    while children:
        child = children.pop()
        if child.type == "enum_body_declarations":
            children.extend(reversed(child.children))
            continue
        if child.type in _FUNCTION_TYPES or (
            node.type == "record_declaration"
            and child.type == "compact_constructor_declaration"
            and _get_func_name(child) == graph.nodes[class_id].name
        ):
            _extract_function(
                child,
                file_path,
                module_id,
                class_id,
                graph,
            )

        elif child.type in _CLASS_NODE_KINDS:
            _extract_class(child, file_path, module_id, graph, class_id)


def _extract_inheritance(
    node: Node,
    class_id: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Record each superclass and interface relationship."""
    if node.type == "object_creation_expression":
        base = node.child_by_field_name("type")
        if base is not None:
            while base.type == "generic_type" and base.named_children:
                base = base.named_children[0]
            graph.edges.append(
                CodeEdge(
                    class_id,
                    f"{module_id}:{node_text(base)}",
                    EdgeKind.INHERITS,
                    EdgeConfidence.INFERRED,
                    make_location(base, graph.nodes[class_id].location.file_path),
                    (("java_anonymous_base", True), ("java_anonymous_type", node_text(base))),
                )
            )
        return
    if node.type == "record_declaration":
        interfaces = node.child_by_field_name("interfaces")
        types = first_child_by_type(interfaces, "type_list") if interfaces is not None else None
        for syntax in types.named_children if types else ():
            base = syntax
            if syntax.type == "annotated_type" and syntax.named_children:
                base = syntax.named_children[-1]
            if base.type not in {"type_identifier", "scoped_type_identifier", "generic_type"}:
                continue
            name = _parse_type_node(base).name
            if name:
                graph.edges.append(
                    CodeEdge(
                        class_id,
                        f"{module_id}:{name}",
                        EdgeKind.IMPLEMENTS,
                        EdgeConfidence.INFERRED,
                        make_location(base, graph.nodes[class_id].location.file_path),
                        (("java_record_interface", name),),
                    )
                )
        return
    for kind, name in java_bases(node):
        graph.edges.append(
            CodeEdge(
                source_id=class_id,
                target_id=f"{module_id}:{name}",
                kind=kind,
                confidence=EdgeConfidence.INFERRED,
            )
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
) -> None:
    """Extract a method or constructor declaration."""
    func_name = name_override or _get_func_name(node)
    if not func_name:
        return

    func_id, kind, container_id = _func_identity(
        func_name,
        module_id,
        class_id,
    )
    if node.type == "lambda_expression":
        kind = NodeKind.FUNCTION
    unit, calls = _function_unit(node, file_path, func_id=func_id, func_name=func_name, kind=kind)
    if node.type == "compact_constructor_declaration" and class_id is not None:
        # JLS §8.10.4.2 derives this signature from the record header.
        unit = replace(
            unit,
            parameters=graph.nodes[class_id].parameters,
            attributes=(*unit.attributes, ("java_compact_constructor", True)),
        )
    body = node.child_by_field_name("body")
    func_id = add_callable(graph, unit)
    add_contains_edge(graph, container_id, func_id)

    _extract_nested_callables(body, file_path, module_id, func_id, graph)
    _add_call_edges(
        calls,
        func_id,
        module_id,
        class_id,
        file_path=file_path,
        graph=graph,
    )


def _get_func_name(node: Node) -> str:
    """Get function name from a method or constructor node."""
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return node_text(name_node)
    return ""


def _func_identity(
    func_name: str,
    module_id: str,
    class_id: str | None,
) -> tuple[str, NodeKind, str]:
    """Return (func_id, kind, container_id) for a function."""
    if class_id is not None:
        return (
            f"{class_id}.{func_name}",
            NodeKind.METHOD,
            class_id,
        )
    return (
        f"{module_id}:{func_name}",
        NodeKind.FUNCTION,
        module_id,
    )


def _walk_body(
    body: Node | None,
    file_path: str,
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    """Walk a function body collecting branches, throws, calls."""
    branches: list[BranchInfo] = []
    exception_types: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    if body is not None:
        _visit_node(
            body,
            file_path,
            branches,
            exception_types,
            calls,
        )
    return branches, exception_types, calls


def _visit_node(
    node: Node,
    file_path: str,
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
) -> None:
    """Recursively visit a node, collecting body info."""
    if node.type in _BODY_BOUNDARIES:
        return
    if node.type in _BRANCH_NODE_TYPES:
        cond = node.child_by_field_name("condition")
        cond_text = node_text(cond) if cond else node.type
        branches.append(
            BranchInfo(
                location=make_location(node, file_path),
                condition=cond_text,
            )
        )

    if node.type in _THROW_TYPES:
        _collect_throw(node, exception_types)

    if node.type == "method_invocation":
        call_name = _extract_call_name(node)
        if call_name:
            calls.append((call_name, node))

    if node.type in {"object_creation_expression", "explicit_constructor_invocation"}:
        target = node.child_by_field_name("type") or node.child_by_field_name("constructor")
        if target is not None:
            calls.append((node_text(target), node))
    for child in node.children:
        _visit_node(
            child,
            file_path,
            branches,
            exception_types,
            calls,
        )


def _extract_call_name(node: Node) -> str:
    """Extract function name from a method_invocation node."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return ""
    obj_node = node.child_by_field_name("object")
    if obj_node is not None:
        return f"{node_text(obj_node)}.{node_text(name_node)}"
    return node_text(name_node)


def _collect_throw(
    node: Node,
    exception_types: list[TypeRef],
) -> None:
    """Extract exception type from a throw statement."""
    for child in node.children:
        if child.type == "object_creation_expression":
            _collect_creation_type(child, exception_types)
            return
        if child.type == "identifier":
            exception_types.append(TypeRef(name=node_text(child)))
            return


def _collect_creation_type(
    node: Node,
    exception_types: list[TypeRef],
) -> None:
    """Extract type name from an object_creation_expression."""
    type_node = node.child_by_field_name("type")
    if type_node is not None:
        exception_types.append(TypeRef(name=node_text(type_node)))
        return
    for child in node.children:
        if child.type in ("type_identifier", "scoped_type_id"):
            exception_types.append(TypeRef(name=node_text(child)))
            return


def _call_confidence(call_name: str) -> EdgeConfidence:
    """Determine call confidence based on call form."""
    if "." not in call_name:
        return EdgeConfidence.CERTAIN
    return EdgeConfidence.INFERRED


def _add_call_edges(
    calls: list[tuple[str, Node]],
    func_id: str,
    module_id: str,
    class_id: str | None,
    *,
    file_path: str,
    graph: CodeGraph,
) -> None:
    """Add CALLS edges for each collected call."""
    for call_name, call_node in calls:
        target_id = _resolve_call_target(
            call_name,
            module_id,
            class_id,
        )
        construction = call_node.type in {
            "object_creation_expression",
            "explicit_constructor_invocation",
        }
        if construction:
            target_id = f"{func_id}.$constructor.{call_name}"
        confidence = EdgeConfidence.UNCERTAIN if construction else _call_confidence(call_name)
        graph.edges.append(
            guard_call(
                CodeEdge(
                    source_id=func_id,
                    target_id=target_id,
                    kind=EdgeKind.CALLS,
                    confidence=confidence,
                    location=make_location(call_node, file_path),
                    attributes=(("binding_blocked", True), ("constructor_type", call_name))
                    if construction
                    else (("bare_name", call_name),)
                    if "." not in call_name
                    else (),
                ),
                call_node,
                graph=graph,
            )
        )


def _extract_parameters(node: Node) -> list[Parameter]:
    """Extract parameters from a method declaration."""
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
        return []

    params: list[Parameter] = []
    for child in params_node.children:
        if child.type in {"formal_parameter", "spread_parameter"}:
            param = _parse_single_param(child)
            if param is not None:
                params.append(param)
    return params


def _parse_single_param(node: Node) -> Parameter | None:
    """Preserve array rank across type, declarator and varargs syntax."""
    if node.type == "spread_parameter":
        # The grammar nests the name under a variable declarator for varargs.
        declarator = first_child_by_type(node, "variable_declarator")
        name_node = declarator.child_by_field_name("name") if declarator is not None else None
        type_node = next(
            (
                c
                for c in node.named_children
                if not c.is_extra and c.type not in {"modifiers", "variable_declarator"}
            ),
            None,
        )
        rank = 1
    else:
        name_node = node.child_by_field_name("name")
        type_node = node.child_by_field_name("type")
        rank = _array_rank(node)
    if name_node is None:
        return None
    name = node_text(name_node)
    type_ref = _parse_type_node(type_node) if type_node else None
    if rank and type_ref is not None:
        type_ref = replace(type_ref, name=type_ref.name + "[]" * rank)
    return Parameter(name=name, type_ref=type_ref)


def _array_rank(node: Node) -> int:
    dimensions = node.child_by_field_name("dimensions")
    return sum(c.type == "[" for c in dimensions.children) if dimensions is not None else 0


def _parse_type_node(type_node: Node) -> TypeRef:
    """Parse a Java type node into a TypeRef."""
    if type_node.type == "generic_type":
        return _parse_generic_type(type_node)
    if type_node.type == "scoped_type_identifier":
        parts = [
            node_text(c)
            for c in walk_owned(
                type_node,
                boundaries=frozenset({"annotation", "marker_annotation", "type_arguments"}),
            )
            if c.type == "type_identifier"
        ]
        return TypeRef(name=".".join(parts))
    if type_node.type == "array_type":
        inner = type_node.child_by_field_name("element")
        if inner:
            base = _parse_type_node(inner)
            return replace(base, name=base.name + "[]" * _array_rank(type_node))
        return TypeRef(name=node_text(type_node))
    return TypeRef(name=node_text(type_node))


def _parse_generic_type(node: Node) -> TypeRef:
    """Parse a generic type like List<Integer> into a TypeRef."""
    name = ""
    args: list[TypeRef] = []
    for child in node.children:
        if child.type in {"type_identifier", "scoped_type_identifier"}:
            name = _parse_type_node(child).name
        elif child.type == "type_arguments":
            for sub in child.children:
                if sub.is_named and sub.type != ",":
                    args.append(_parse_type_node(sub))
    return TypeRef(name=name, generic_args=tuple(args))


def _extract_return_type(node: Node) -> TypeRef | None:
    """Extract return type from a method declaration."""
    type_node = node.child_by_field_name("type")
    if type_node is None:
        return None
    return _parse_type_node(type_node)


def _extract_docstring(node: Node) -> str | None:
    """Extract Javadoc comments (/** ... */) preceding a node."""
    sibling = node.prev_named_sibling
    if sibling is None:
        return None
    if sibling.type in ("block_comment", "comment"):
        text = node_text(sibling)
        if text.startswith("/**"):
            return _clean_javadoc(text)
    return None


def _clean_javadoc(text: str) -> str:
    """Strip Javadoc delimiters and leading asterisks."""
    text = text[3:]
    if text.endswith("*/"):
        text = text[:-2]
    lines: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("*"):
            stripped = stripped[1:].strip()
        lines.append(stripped)
    return "\n".join(line for line in lines if line).strip()


def _resolve_call_target(
    call_name: str,
    module_id: str,
    class_id: str | None,
) -> str:
    """Resolve a call name to a target node ID (best effort)."""
    if "." not in call_name:
        if class_id is not None:
            return f"{class_id}.{call_name}"
        return f"{module_id}:{call_name}"
    return call_name


def _extract_import(node: Node, graph: CodeGraph) -> None:
    """Extract import declarations as dependency info."""
    parts: list[str] = []
    for child in node.children:
        if child.is_named:
            text = node_text(child)
            parts.append(text)
    if parts:
        full_path = parts[0]
        pkg_name = full_path.split(".")[0]
        if pkg_name not in graph.dependencies:
            graph.dependencies.append(pkg_name)


def _servlet_namespace(node: Node) -> str | None:
    """Distinguish Jakarta's callback set from the older javax API."""
    if node.child_by_field_name("superclass") is None:
        return None
    raw = next((name for kind, name in java_bases(node) if kind == EdgeKind.INHERITS), "")
    packages = {"javax.servlet.http", "jakarta.servlet.http"}
    if raw != "HttpServlet":
        package, _, name = raw.rpartition(".")
        return package if name == "HttpServlet" and package in packages else None
    root = node
    while root.parent is not None:
        root = root.parent
    wildcards: set[str] = set()
    imports = explicit_imports(root, wildcards=wildcards)
    if raw in imports:
        package = (imports[raw] or "").rpartition(".")[0]
        return package if package in packages else None
    candidates = packages & wildcards
    return next(iter(candidates)) if len(candidates) == 1 else None


def _bind_constructors(graph: CodeGraph, calls: JavaCalls) -> None:
    _bind_anonymous_bases(graph)
    _bind_anonymous_calls(graph)
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    bases = {e.source_id: e.target_id for e in graph.edges if e.kind == EdgeKind.INHERITS}
    types: dict[str, list[str]] = {}
    constructors: dict[str, list[str]] = {}
    records: set[str] = set()
    for unit in graph.nodes.values():
        if unit.kind == NodeKind.CLASS:
            types.setdefault(unit.name, []).append(unit.id)
            if dict(unit.attributes).get("java_record"):
                records.add(unit.id)
        _index_constructor(unit, graph, owners, constructors)
    for type_id in records:
        targets = constructors.get(type_id, [])
        owner = graph.nodes[type_id]
        if len(targets) == 1 and graph.nodes[targets[0]].parameters != owner.parameters:
            # A lone convenience constructor still competes with an implicit canonical one.
            del constructors[type_id]
    scope = RecordScope(graph, owners, records, calls.java_types) if records else None
    for i, edge in enumerate(graph.edges):
        if scope and edge.kind == EdgeKind.IMPLEMENTS:
            graph.edges[i] = scope.interface_edge(edge)
        elif edge.kind == EdgeKind.CALLS:
            graph.edges[i] = _constructor_edge(edge, owners, bases, types, constructors, scope)


def _bind_anonymous_bases(graph: CodeGraph) -> None:
    """Revisit anonymous base types after a directory merge supplies declarations."""
    types: dict[str, list[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind in {NodeKind.CLASS, NodeKind.INTERFACE}:
            qualified = unit.id.split(":", 1)[-1]
            package = _package_of(graph, unit.id)
            types.setdefault(f"{package}.{qualified}".lstrip("."), []).append(unit.id)
    edges = []
    for edge in graph.edges:
        raw = dict(edge.attributes).get("java_anonymous_type")
        if isinstance(raw, str):
            module = edge.source_id.split(":", 1)[0]
            scope = edge.source_id.split(":", 1)[-1].split(".")[:-1]
            candidates = []
            for depth in range(len(scope), -1, -1):
                candidate = f"{module}:{'.'.join([*scope[:depth], raw])}"
                unit = graph.nodes.get(candidate)
                if unit is not None and unit.kind in {NodeKind.CLASS, NodeKind.INTERFACE}:
                    candidates = [candidate]
                    break
            if not candidates:
                package = _package_of(graph, edge.source_id)
                qualified = f"{package}.{raw}".lstrip(".") if "." not in raw else raw
                candidates = types.get(qualified, [])
            target_id = candidates[0] if len(candidates) == 1 else f"{module}:{raw}"
            target = graph.nodes.get(target_id)
            kind = (
                EdgeKind.IMPLEMENTS
                if target is not None and target.kind == NodeKind.INTERFACE
                else EdgeKind.INHERITS
                if target is not None and target.kind == NodeKind.CLASS
                else EdgeKind.TYPE_USES
            )
            edge = replace(edge, kind=kind, target_id=target_id)
        edges.append(edge)
    graph.edges[:] = edges


def _bind_anonymous_calls(graph: CodeGraph) -> None:
    """Prefer an anonymous subclass's inherited methods over enclosing methods.

    Only a unique declaration along an inspected class chain can bind. Unknown
    bases, overloads, interface dispatch and cycles retain an uncertain target.
    """
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    bases = {
        e.source_id: e.target_id
        for e in graph.edges
        if e.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS, EdgeKind.TYPE_USES}
        and (e.kind == EdgeKind.INHERITS or dict(e.attributes).get("java_anonymous_base"))
    }
    anonymous = {e.source_id for e in graph.edges if dict(e.attributes).get("java_anonymous_base")}
    interfaces: dict[str, list[str]] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.IMPLEMENTS:
            interfaces.setdefault(edge.source_id, []).append(edge.target_id)
    methods: dict[tuple[str, str], list[CodeUnit]] = {}
    for unit in graph.nodes.values():
        if unit.kind == NodeKind.METHOD:
            methods.setdefault((owners.get(unit.id, ""), unit.name), []).append(unit)
    edges = []
    for edge in graph.edges:
        name = dict(edge.attributes).get("bare_name")
        owner = edge.source_id
        while owner in owners and graph.nodes[owner].kind not in {
            NodeKind.CLASS,
            NodeKind.INTERFACE,
        }:
            owner = owners[owner]
        if edge.kind != EdgeKind.CALLS or not isinstance(name, str) or owner not in anonymous:
            edges.append(edge)
            continue
        if methods.get((owner, name)):
            # Keep the existing local declaration/overload binder's decision.
            edges.append(edge)
            continue
        current = owner
        seen = set()
        signatures: dict[tuple[TypeRef | None, ...], list[str]] = {}
        uncertain = False
        fallback_uncertain = False
        blocks_fallback = False
        while current not in seen:
            seen.add(current)
            unit = graph.nodes.get(current)
            declarations = methods.get((current, name), [])
            blocks_fallback |= bool(declarations)
            if interfaces.get(current):
                fallback_uncertain = True
                blocks_fallback |= any(
                    methods.get((interface, name)) for interface in interfaces[current]
                )
            if unit is None or unit.kind != NodeKind.CLASS:
                uncertain = True
                break
            level: dict[tuple[TypeRef | None, ...], list[str]] = {}
            for method in declarations:
                attributes = dict(method.attributes)
                same_package = _package_of(graph, method.id) == _package_of(graph, owner)
                if not attributes.get("java_private") and (
                    same_package or not attributes.get("java_package_private")
                ):
                    signature = tuple(p.type_ref for p in method.parameters)
                    level.setdefault(signature, []).append(method.id)
            for signature, targets in level.items():
                signatures.setdefault(signature, targets)
            if current not in bases:
                break
            current = bases[current]
        else:
            uncertain = True
            blocks_fallback = True
        candidates = [target for targets in signatures.values() for target in targets]
        if len(candidates) == 1 and not uncertain:
            edge = replace(edge, target_id=candidates[0], confidence=EdgeConfidence.INFERRED)
        else:
            target = graph.nodes.get(edge.target_id)
            enclosing = owners.get(owner)
            while enclosing is not None and enclosing != owners.get(edge.target_id):
                enclosing = owners.get(enclosing)
            if (
                not candidates
                and not blocks_fallback
                and enclosing is not None
                and target is not None
                and target.kind == NodeKind.METHOD
                and target.origin == NodeOrigin.SOURCE
            ):
                edge = replace(
                    edge,
                    confidence=(
                        EdgeConfidence.UNCERTAIN
                        if uncertain or fallback_uncertain
                        else EdgeConfidence.INFERRED
                    ),
                )
            else:
                edge = replace(
                    edge, target_id=f"{owner}.{name}@inherited", confidence=EdgeConfidence.UNCERTAIN
                )
        edges.append(edge)
    graph.edges[:] = edges


def _package_of(graph: CodeGraph, ident: str) -> str:
    module = graph.nodes.get(ident.split(":", 1)[0])
    return str(dict(module.attributes).get("java_package", "")) if module is not None else ""


def _modifiers(node: Node) -> set[str]:
    # Some grammars wrap the keyword in a named visibility or modifier node.
    return {
        node_text(flag)
        for child in node.named_children
        if child.type == "modifiers"
        for flag in child.children
        if not flag.is_named or flag.type in {"visibility", "modifier"}
    }


def _package_private(node: Node, flags: set[str]) -> bool:
    owner = node.parent.parent if node.parent is not None else None
    return not flags & {"public", "protected", "private"} and (
        owner is None or owner.type not in {"interface_declaration", "annotation_type_declaration"}
    )


def _index_constructor(
    unit: CodeUnit,
    graph: CodeGraph,
    owners: dict[str, str],
    constructors: dict[str, list[str]],
) -> None:
    owner = graph.nodes.get(owners.get(unit.id, ""))
    if (
        unit.kind == NodeKind.METHOD
        and owner is not None
        and unit.name == owner.name
        and unit.return_type is None
    ):
        constructors.setdefault(owner.id, []).append(unit.id)


def _constructor_edge(
    edge: CodeEdge,
    owners: dict[str, str],
    bases: dict[str, str],
    types: dict[str, list[str]],
    constructors: dict[str, list[str]],
    scope: RecordScope | None,
) -> CodeEdge:
    name = dict(edge.attributes).get("constructor_type")
    if not isinstance(name, str):
        return edge
    owner = owners.get(edge.source_id, "")
    candidates = _constructor_types(name, owner, bases, types)
    if scope and name not in {"this", "super"}:
        candidates = scope.constructor_types(edge, name, candidates)
    targets = constructors.get(candidates[0], []) if len(candidates) == 1 else []
    if len(targets) == 1:
        return replace(
            edge,
            target_id=targets[0],
            confidence=EdgeConfidence.INFERRED,
            attributes=tuple((k, v) for k, v in edge.attributes if k != "binding_blocked"),
        )
    return (
        replace(edge, target_id=f"{edge.source_id}.$constructor.{name}")
        if name in {"this", "super"}
        else edge
    )


def _constructor_types(
    name: str,
    owner: str,
    bases: dict[str, str],
    types: dict[str, list[str]],
) -> list[str]:
    if name == "this":
        return [owner]
    if name == "super":
        return [bases[owner]] if owner in bases else []
    return types.get(name, [])


def _extract_nested_callables(
    body: Node | None, file_path: str, module_id: str, func_id: str, graph: CodeGraph
) -> None:
    if body is not None:
        for nested in walk_owned(
            body,
            root_is_owner=False,
            boundaries=_BODY_BOUNDARIES,
        ):
            if nested.type == "lambda_expression":
                _extract_function(
                    nested,
                    file_path,
                    module_id,
                    func_id,
                    graph,
                    name_override=(
                        f"$lambda@{nested.start_point.row + 1}_{nested.start_point.column}"
                    ),
                )
            elif nested.type in {"class_declaration", "record_declaration"}:
                _extract_class(nested, file_path, module_id, graph, func_id)
            elif (
                nested.type == "class_body"
                and nested.parent is not None
                and nested.parent.type == "object_creation_expression"
            ):
                _extract_class(
                    nested.parent,
                    file_path,
                    module_id,
                    graph,
                    func_id,
                    name_override=(
                        f"$anonymous@{nested.start_point.row + 1}_{nested.start_point.column}"
                    ),
                )


def _function_unit(
    node: Node, file_path: str, *, func_id: str, func_name: str, kind: NodeKind
) -> tuple[CodeUnit, list[tuple[str, Node]]]:
    params = _extract_parameters(node)
    flags = _modifiers(node)
    return_type = _extract_return_type(node)
    body = node.child_by_field_name("body")
    branches, exception_types, calls = _walk_body(
        body,
        file_path,
    )

    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=kind,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        type_parameters=extract_type_parameters(node),
        cyclomatic_complexity=compute_complexity(branches),
        branches=tuple(branches),
        docstring=_extract_docstring(node),
        attributes=(
            ("java_private", "private" in flags),
            ("java_static", "static" in flags),
        )
        + ((("java_native", True),) if "native" in flags else ())
        + ((("java_package_private", True),) if _package_private(node, flags) else ())
        + ((("java_protected", True),) if "protected" in flags else ()),
    )
    return unit, calls
