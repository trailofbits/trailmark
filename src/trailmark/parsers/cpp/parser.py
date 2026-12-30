"""C++ language parser using tree-sitter."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from tree_sitter import Node, Parser, Point, Tree
from tree_sitter_language_pack import get_language

from trailmark.models._replace import replace
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.exceptions import ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    SourceLocation,
    TypeRef,
)
from trailmark.parsers._binding_index import binding_scope, index_tree, syntax_nodes, units_at
from trailmark.parsers._bindings import guard_call, scope_syntax
from trailmark.parsers._c_conditional_guards import (
    collect_guarded_evidence,
    conditional_children,
    conditional_target,
    conditional_type_id,
    conditional_types,
)
from trailmark.parsers._c_conditional_recovery import (
    mark_conditional_calls,
    recover_conditional_profiles,
)
from trailmark.parsers._c_exports import CALLABLE_NODES, index_c_declarations
from trailmark.parsers._c_signature_macros import (
    _expander,
    recover_signature_macros,
    signature_attributes,
    signature_for,
    signature_scope,
)
from trailmark.parsers._c_trailing_annotations import (
    record_declaration_markers,
    recover_trailing_annotations,
)
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    collect_body_info,
    compute_complexity,
    extract_type_parameters,
    link_cross_file_calls,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
    planned_root,
    with_body_boundaries,
)
from trailmark.parsers._declarations import (
    add_callable,
    add_type,
    bind_lexical_calls,
    callable_scope,
    resolve_local_method_calls,
)
from trailmark.parsers._exceptions import exception_syntax, with_exception_events
from trailmark.parsers._nesting import bounded_nesting
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.c._references import (
    REFERENCE_CANDIDATES,
    REFERENCE_SYNTAX,
    collect_function_references,
)
from trailmark.parsers.cpp._block_macros import (
    RecoveredBody,
    mark_recovered_bodies,
    recover_block_bodies,
)
from trailmark.parsers.cpp._cast_receivers import (
    bind_cast_calls,
    call_attributes,
    class_attributes,
)
from trailmark.parsers.cpp._declaration_markers import (
    DeclarationMarker,
    recover_declaration_markers,
)
from trailmark.parsers.cpp._export_markers import (
    ExportMarker,
    mark_recovered_classes,
    recover_export_markers,
)
from trailmark.parsers.cpp._qualified_calls import (
    bind_namespace_calls,
    cpp_header_facts,
    guard_qualified_macros,
    wrapper_attributes,
)

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "for_statement",
        "while_statement",
        "do_statement",
        "case_statement",
        "conditional_expression",
        "catch_clause",
    }
)

_THROW_TYPES = frozenset({"throw_statement"})

_EXTENSIONS = (".cpp", ".hpp", ".cc", ".hh", ".cxx", ".hxx", ".h")

_CPP_TYPE_NODES = frozenset(
    {
        "type_identifier",
        "primitive_type",
        "sized_type_specifier",
        "template_type",
    }
)


_DEFERRED_TYPES = frozenset({"lambda_expression", "class_specifier", "struct_specifier"})
_DEFERRED_BOUNDARIES = _DEFERRED_TYPES | {"function_definition"}
_OPERAND_SYNTAX = frozenset(
    {
        "sizeof_expression",
        "decltype",
        "simple_requirement",
        "compound_requirement",
        "call_expression",
        "compound_statement",
    }
)
_UNEVALUATED: ContextVar[tuple[tuple[Point, Point | None], ...]] = ContextVar(
    "cpp_unevaluated", default=()
)
_INDEXED_SYNTAX = (
    CALLABLE_NODES
    | {"class_specifier", "type_identifier"}
    | _OPERAND_SYNTAX
    | {
        "comment",
        "string_literal",
        "char_literal",
        "raw_string_literal",
        "number_literal",
        "system_lib_string",
        "preproc_def",
        "preproc_function_def",
        "namespace_definition",
    }
    | _BRANCH_NODE_TYPES
    | _THROW_TYPES
    | _DEFERRED_BOUNDARIES
    | scope_syntax("cpp")
    | REFERENCE_SYNTAX
    | exception_syntax("cpp")
)


def _recover_syntax(
    parser: Parser, source: bytes, original: Tree
) -> tuple[
    Tree, tuple[ExportMarker, ...], tuple[DeclarationMarker, ...], tuple[RecoveredBody, ...]
]:
    recovered, markers = recover_export_markers(parser, source, original)
    recovered, declarations = recover_declaration_markers(parser, source, recovered)
    recovered, bodies = recover_block_bodies(parser, source, recovered)
    # A repaired body can expose a previously swallowed class boundary.
    more_markers: tuple[ExportMarker, ...] = ()
    more_declarations: tuple[DeclarationMarker, ...] = ()
    if recovered is not original:
        recovered, more_markers = recover_export_markers(parser, source, recovered)
        markers = (*markers, *more_markers)
        recovered, more_declarations = recover_declaration_markers(parser, source, recovered)
        declarations = (*declarations, *more_declarations)
    if more_markers or more_declarations:
        recovered, more_bodies = recover_block_bodies(parser, source, recovered)
        bodies = (*bodies, *more_bodies)
    recovered, trailing = recover_trailing_annotations(parser, source, recovered)
    if recovered is not original:
        index_tree(recovered.root_node, _INDEXED_SYNTAX, (REFERENCE_CANDIDATES,))
    return recovered, markers, (*declarations, *trailing), bodies


class CppParser:
    """Parses C++ source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "cpp"

    def __init__(self) -> None:
        self._parser = Parser(get_language("cpp"))

    @binding_scope
    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse one file, retaining bounded conditional owner alternatives."""
        source = Path(file_path).read_bytes()
        original = self._parser.parse(source)
        expand = _expander(self._parser, original, file_path)

        def parse_view(tree: Tree, view: bytes) -> tuple[CodeGraph, Tree]:
            return self._parse_view(
                file_path, view, tree, original=original, physical=source, expand=expand
            )

        return recover_conditional_profiles(self._parser, source, original, parse_view)

    @binding_scope
    def _parse_view(
        self,
        file_path: str,
        source: bytes,
        tree: Tree,
        *,
        original: Tree,
        physical: bytes,
        expand: Callable[[str, int], str | None],
    ) -> tuple[CodeGraph, Tree]:
        graph = CodeGraph(language="cpp", root_path=file_path)
        index_tree(tree.root_node, _INDEXED_SYNTAX, (REFERENCE_CANDIDATES,))
        graph._parse_state.c_declarations[file_path] = index_c_declarations(
            tree.root_node, self._parser.language, "cpp", source
        )
        graph._parse_state.c_headers[file_path] = cpp_header_facts(physical, original.root_node)
        module_id = module_id_from_path(file_path)
        recovered, markers, declaration_markers, bodies = _recover_syntax(
            self._parser, source, tree
        )
        recovered, signatures = recover_signature_macros(
            self._parser, source, recovered, path=file_path, language="cpp", expand=expand
        )
        add_module_node(original.root_node, file_path, module_id, graph)
        with (
            signature_scope(signatures),
            _operand_scope(recovered.root_node),
            conditional_types(recovered.root_node, physical),
        ):
            with callable_scope(graph):
                _visit_module(recovered.root_node, file_path, module_id, graph)
            mark_recovered_classes(graph, markers)
            mark_recovered_bodies(graph, bodies)
            if declaration_markers:
                record_declaration_markers(graph, module_id, declaration_markers)
            _bind_out_of_line_methods(graph)
            resolve_local_method_calls(graph)
            bind_lexical_calls(graph)
            bind_namespace_calls(graph, recovered.root_node, module_id)
            # Directory lookup must wait for the selected headers, including #undef.
            if planned_root() is None:
                guard_qualified_macros(graph)
            bind_cast_calls(graph)
            collect_function_references(recovered.root_node, module_id, graph, exclude=_unevaluated)
            collect_guarded_evidence(recovered.root_node, file_path, graph, source=physical)
            _filter_operand_evidence(graph)
            _guard_excess_arguments(graph, recovered.root_node)
        unit = graph.nodes[module_id]
        graph.nodes[module_id] = replace(
            unit, location=make_location(original.root_node, file_path)
        )
        return graph, recovered

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all C++ files under dir_path into a merged graph."""
        return parse_directory(
            self.parse_file,
            "cpp",
            dir_path,
            _EXTENSIONS,
            link_calls=_link_cpp_calls,
            parser_factory=CppParser,
        )


def _link_cpp_calls(graph: CodeGraph) -> None:
    _bind_out_of_line_methods(graph)
    resolve_local_method_calls(graph)
    bind_lexical_calls(graph)
    guard_qualified_macros(graph)
    bind_cast_calls(graph)
    link_cross_file_calls(graph)
    mark_conditional_calls(graph)


def _bind_out_of_line_methods(graph: CodeGraph) -> None:
    """Attach simple qualified definitions to an identifiable class owner."""
    qualified_functions = [
        unit
        for unit in graph.nodes.values()
        if unit.kind == NodeKind.FUNCTION and "::" in unit.name
    ]
    if not qualified_functions:
        return
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    types: dict[str, list[CodeUnit]] = {}
    local_types: dict[tuple[str, str], list[CodeUnit]] = {}
    for unit in graph.nodes.values():
        if unit.kind not in {NodeKind.CLASS, NodeKind.STRUCT, NodeKind.NAMESPACE}:
            continue
        if dict(unit.attributes).get("declaration_only"):
            continue
        qualified_name = unit.id.split(":", 1)[-1]
        types.setdefault(qualified_name, []).append(unit)
        local_types.setdefault((unit.location.file_path, qualified_name), []).append(unit)
        # An unnamed namespace injects its names into the enclosing namespace,
        # but those names must never identify an owner in another source file.
        if "$anonymous" in qualified_name.split("."):
            visible_name = ".".join(p for p in qualified_name.split(".") if p != "$anonymous")
            local_types.setdefault((unit.location.file_path, visible_name), []).append(unit)
    replacements: dict[str, str] = {}
    for unit in qualified_functions:
        qualifier, name = unit.name.rsplit("::", 1)
        if not all(part.isidentifier() for part in qualifier.split("::")):
            continue
        if not name.removeprefix("~").isidentifier():
            continue
        owner = owners.get(unit.id, "")
        container = graph.nodes.get(owner)
        if container is None or container.kind not in {NodeKind.MODULE, NodeKind.NAMESPACE}:
            continue
        prefix = (
            container.id.split(":", 1)[-1] + "." if container.kind == NodeKind.NAMESPACE else ""
        )
        owner_name = prefix + qualifier.replace("::", ".")
        candidates = local_types.get((unit.location.file_path, owner_name)) or types.get(
            owner_name, []
        )
        if len(candidates) != 1 or candidates[0].kind not in {NodeKind.CLASS, NodeKind.STRUCT}:
            continue
        replacements[unit.id] = candidates[0].id
        graph.nodes[unit.id] = replace(unit, name=name, kind=NodeKind.METHOD)
    if not replacements:
        return
    graph.edges[:] = [
        replace(edge, source_id=replacements[edge.target_id])
        if edge.kind == EdgeKind.CONTAINS and edge.target_id in replacements
        else edge
        for edge in graph.edges
    ]


def _visit_module(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Walk the top-level of a C++ module."""
    add_module_node(root, file_path, module_id, graph)
    for child in root.children:
        _visit_top_level_node(
            child,
            file_path,
            module_id,
            None,
            graph,
        )


def _visit_top_level_node(
    child: Node,
    file_path: str,
    module_id: str,
    class_id: str | None,
    graph: CodeGraph,
) -> None:
    """Dispatch a single top-level C++ node."""
    if child.type == "function_definition":
        _extract_function(
            child,
            file_path,
            module_id,
            class_id,
            graph,
        )
    elif child.type == "preproc_include":
        _extract_include(child, graph)
    elif child.type in ("type_definition", "declaration"):
        _extract_type_def(
            child,
            file_path,
            module_id,
            graph,
        )
    elif child.type in (
        "linkage_specification",
        "declaration_list",
        "preproc_if",
        "preproc_ifdef",
        "preproc_else",
        "preproc_elif",
        "preproc_elifdef",
        "ERROR",
    ):
        for nested in child.children:
            _visit_top_level_node(nested, file_path, module_id, class_id, graph)
    elif child.type in _TYPE_EXTRACTORS:
        _TYPE_EXTRACTORS[child.type](child, file_path, module_id, graph)
    elif child.type == "template_declaration":
        _visit_template_body(
            child,
            file_path,
            module_id,
            class_id,
            graph,
        )


def _visit_template_body(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str | None,
    graph: CodeGraph,
) -> None:
    """Visit the body of a template_declaration."""
    for child in node.children:
        if child.type == "function_definition":
            _extract_function(child, file_path, module_id, class_id, graph, generic_node=node)
        elif child.type == "class_specifier":
            _extract_class(child, file_path, module_id, graph, node)
        elif child.type == "struct_specifier":
            _extract_struct(child, file_path, module_id, graph, node)
        elif child.type in ("declaration", "type_definition"):
            _visit_top_level_node(
                child,
                file_path,
                module_id,
                class_id,
                graph,
            )


def _owned_id(owner: str, name: str) -> str:
    return f"{owner}.{name}" if ":" in owner else f"{owner}:{name}"


def _owner(node: Node, module: str, graph: CodeGraph) -> str:
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.type in {
            "namespace_definition",
            "class_specifier",
            "struct_specifier",
            "function_definition",
            "lambda_expression",
        }:
            candidates = [
                unit.id
                for unit in units_at(ancestor, graph.root_path)
                if unit.kind
                in {
                    NodeKind.NAMESPACE,
                    NodeKind.CLASS,
                    NodeKind.STRUCT,
                    NodeKind.METHOD,
                    NodeKind.FUNCTION,
                }
            ]
            if len(candidates) == 1:
                return candidates[0]
            if ancestor.type == "namespace_definition":
                name = ancestor.child_by_field_name("name")
                return _owned_id(
                    _owner(ancestor, module, graph),
                    node_text(name).replace("::", ".") if name else "$anonymous",
                )
        ancestor = ancestor.parent
    return module


@bounded_nesting
def _extract_namespace(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a namespace definition and its contents."""
    name_node = node.child_by_field_name("name")
    ns_name = node_text(name_node).replace("::", ".") if name_node is not None else "$anonymous"
    owner = _owner(node, module_id, graph)
    ns_id = _owned_id(owner, ns_name)
    location = make_location(node, file_path)

    unit = CodeUnit(
        id=ns_id,
        name=ns_name,
        kind=NodeKind.NAMESPACE,
        location=location,
    )
    if ns_id not in graph.nodes:
        add_type(graph, unit)
        add_contains_edge(graph, owner, ns_id)

    body = node.child_by_field_name("body")
    if body is None:
        return
    for child in body.children:
        _visit_top_level_node(
            child,
            file_path,
            module_id,
            None,
            graph,
        )


def _extract_type_def(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract class, struct, or enum from a declaration."""
    for child in node.children:
        if child.type == "class_specifier":
            _extract_class(child, file_path, module_id, graph)
        elif child.type == "struct_specifier":
            _extract_struct(child, file_path, module_id, graph)
        elif child.type == "enum_specifier":
            _extract_enum(child, file_path, module_id, graph)


@bounded_nesting
def _extract_class(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    generic_node: Node | None = None,
) -> None:
    """Extract a class definition and its methods."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    class_name = node_text(name_node)
    owner = _owner(node, module_id, graph)
    class_id = conditional_type_id(node, _owned_id(owner, class_name))
    location = make_location(node, file_path)
    declaration_only = node.child_by_field_name("body") is None

    unit = CodeUnit(
        id=class_id,
        name=class_name,
        kind=NodeKind.CLASS,
        location=location,
        type_parameters=extract_type_parameters(generic_node or node),
        attributes=class_attributes(node)
        + ((("declaration_only", True),) if declaration_only else ()),
        docstring=_extract_docstring(node),
    )
    add_type(graph, unit)
    add_contains_edge(graph, owner, class_id)

    _extract_base_classes(node, class_id, module_id, graph)
    _visit_class_body(node, file_path, module_id, class_id, graph)


def _extract_base_classes(
    node: Node,
    class_id: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract INHERITS edges from base_class_clause."""
    for child in node.children:
        if child.type == "base_class_clause":
            _process_base_clause(
                child,
                class_id,
                module_id,
                graph,
            )
            return


def _process_base_clause(
    clause: Node,
    class_id: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Process base_class_clause children for base names."""
    for child in clause.children:
        if child.type == "type_identifier":
            base_name = node_text(child)
            base_id = conditional_target(graph, class_id, base_name, child.start_point.row + 1)
            graph.edges.append(
                CodeEdge(
                    source_id=class_id,
                    target_id=base_id or f"{module_id}:{base_name}",
                    kind=EdgeKind.INHERITS,
                    confidence=EdgeConfidence.INFERRED,
                )
            )


def _visit_class_body(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str,
    graph: CodeGraph,
) -> None:
    """Visit children of a class body for methods."""
    body = node.child_by_field_name("body")
    if body is None:
        return
    for child in conditional_children(body):
        if child.type == "function_definition":
            _extract_function(
                child,
                file_path,
                module_id,
                class_id,
                graph,
            )
        elif child.type == "template_declaration":
            _visit_template_body(child, file_path, module_id, class_id, graph)
        elif child.type == "declaration":
            _check_inline_method(
                child,
                file_path,
                module_id,
                class_id,
                graph,
            )
        elif child.type in {
            "class_specifier",
            "struct_specifier",
            "enum_specifier",
            "field_declaration",
        }:
            _visit_top_level_node(child, file_path, module_id, class_id, graph)
            if child.type == "field_declaration":
                _extract_type_def(child, file_path, module_id, graph)
        elif child.type == "access_specifier":
            continue


def _check_inline_method(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str,
    graph: CodeGraph,
) -> None:
    """Check if a declaration contains an inline method."""
    for child in node.children:
        if child.type == "function_definition":
            _extract_function(
                child,
                file_path,
                module_id,
                class_id,
                graph,
            )


@bounded_nesting
def _extract_struct(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    generic_node: Node | None = None,
) -> None:
    """Extract a struct definition."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    struct_name = node_text(name_node)
    owner = _owner(node, module_id, graph)
    struct_id = conditional_type_id(node, _owned_id(owner, struct_name))
    location = make_location(node, file_path)
    declaration_only = node.child_by_field_name("body") is None

    unit = CodeUnit(
        id=struct_id,
        name=struct_name,
        kind=NodeKind.STRUCT,
        location=location,
        type_parameters=extract_type_parameters(generic_node or node),
        attributes=class_attributes(node)
        + ((("declaration_only", True),) if declaration_only else ()),
    )
    add_type(graph, unit)
    add_contains_edge(graph, owner, struct_id)
    _extract_base_classes(node, struct_id, module_id, graph)
    _visit_class_body(node, file_path, module_id, struct_id, graph)


def _extract_enum(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract an enum definition."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    enum_name = node_text(name_node)
    owner = _owner(node, module_id, graph)
    enum_id = conditional_type_id(node, _owned_id(owner, enum_name))
    location = make_location(node, file_path)

    unit = CodeUnit(
        id=enum_id,
        name=enum_name,
        kind=NodeKind.ENUM,
        location=location,
        attributes=(
            (("declaration_only", True),) if node.child_by_field_name("body") is None else ()
        ),
    )
    add_type(graph, unit)
    add_contains_edge(graph, owner, enum_id)


@bounded_nesting
def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    class_id: str | None,
    graph: CodeGraph,
    *,
    generic_node: Node | None = None,
    name_override: str | None = None,
) -> None:
    """Extract a C++ function or method definition."""
    signature = signature_for(node)
    func_name = name_override or (
        signature.name if signature is not None else _get_function_name(node)
    )
    if not func_name:
        return

    if class_id is not None:
        func_id = f"{class_id}.{func_name}"
        kind = NodeKind.FUNCTION if node.type == "lambda_expression" else NodeKind.METHOD
        container_id = class_id
    else:
        container_id = _owner(node, module_id, graph)
        func_id = _owned_id(container_id, func_name.replace("::", "."))
        kind = NodeKind.FUNCTION

    (unit, calls), boundaries = _function_with_boundaries(
        node, file_path, func_id=func_id, func_name=func_name, kind=kind, generic_node=generic_node
    )
    body = node.child_by_field_name("body")
    func_id = add_callable(graph, unit)
    add_contains_edge(graph, container_id, func_id)

    if body is not None and boundaries:
        branches, exception_types = list(unit.branches), list(unit.exception_types)
        _extract_deferred_callables(
            body,
            boundaries,
            file_path,
            module_id,
            func_id,
            graph,
            branches=branches,
            exception_types=exception_types,
            calls=calls,
        )
        graph.nodes[func_id] = replace(
            graph.nodes[func_id],
            branches=tuple(branches),
            exception_types=tuple(exception_types),
            cyclomatic_complexity=compute_complexity(branches),
        )
    _add_call_edges(calls, func_id, module_id, file_path, graph)


@contextmanager
def _operand_scope(root: Node) -> Generator[None]:
    """Index the enclosing unevaluated operand at each change of evaluation context."""
    bounds: list[tuple[Point, Point | None]] = []
    restore: list[tuple[Point, Point | None]] = []

    def finish_before(point: Point) -> None:
        while restore and restore[-1][0] <= point:
            bounds.append(restore.pop())

    for node in syntax_nodes(root, _OPERAND_SYNTAX):
        finish_before(node.start_point)
        enclosing = bounds[-1][1] if bounds else None
        if enclosing is not None:
            # A closure's initialization is unevaluated, but its body is a
            # separate callable. Its type can escape through decltype.
            if node.type != "compound_statement" or not (
                node.parent and node.parent.type == "lambda_expression"
            ):
                continue
        elif node.type == "compound_statement":
            continue
        elif node.type == "call_expression":
            # The C++ grammar parses the noexcept operator as a call, unlike
            # a function's noexcept specifier, which has its own syntax node.
            callee = node.child_by_field_name("function")
            if callee is None or callee.type != "identifier" or callee.text != b"noexcept":
                continue
        restore.append((node.end_point, enclosing))
        bounds.append((node.start_point, node.end_point if enclosing is None else None))
    finish_before(root.end_point)
    token = _UNEVALUATED.set(tuple(bounds))
    try:
        yield
    finally:
        _UNEVALUATED.reset(token)


def _unevaluated(node: Node | SourceLocation) -> bool:
    bounds = _UNEVALUATED.get()
    if not bounds:
        return False
    if isinstance(node, SourceLocation):
        start = Point(node.start_line - 1, node.start_col or 0)
        end = Point(node.end_line - 1, node.end_col or 0)
    else:
        start, end = node.start_point, node.end_point
    index = bisect_right(bounds, start, key=lambda entry: entry[0])
    # A ternary can start at the same position as its noexcept condition.
    return index > 0 and (limit := bounds[index - 1][1]) is not None and end <= limit


def _filter_operand_evidence(graph: CodeGraph) -> None:
    """Apply the same rule to syntax collected independently of call edges."""
    if not _UNEVALUATED.get():
        return
    for key, facts in graph.error_evidence.items():
        uses = tuple(use for use in facts.uses if not _unevaluated(use.call))
        # GNU statement expressions can contain returns and entire try blocks.
        returns = tuple(r for r in facts.returns if not _unevaluated(r.location))
        exits = tuple(e for e in facts.exits if not _unevaluated(e.block))
        if uses != facts.uses or returns != facts.returns or exits != facts.exits:
            gaps = facts.gaps
            if facts.returns and not returns:
                gaps = tuple(g for g in gaps if g != "status_convention_unknown")
            graph.error_evidence[key] = replace(
                facts, uses=uses, returns=returns, exits=exits, gaps=gaps
            )
        unit = graph.nodes[key]
        events = [
            e
            for e in unit.exception_events
            if e.kind == ExceptionEventKind.DECLARES or not _unevaluated(e.location)
        ]
        if len(events) != len(unit.exception_events):
            unit = with_exception_events(unit, events, graph.language)
        branches = [b for b in unit.branches if not _unevaluated(b.location)]
        if len(branches) != len(unit.branches):
            unit = replace(
                unit, branches=tuple(branches), cyclomatic_complexity=compute_complexity(branches)
            )
        graph.nodes[key] = unit


def _add_call_edges(
    calls: list[tuple[str, Node]],
    func_id: str,
    module_id: str,
    file_path: str,
    graph: CodeGraph,
) -> None:
    """Create CALLS edges from collected call expressions."""
    for call_name, call_node in calls:
        if _unevaluated(call_node):
            continue
        qualified = "." in call_name or "->" in call_name or "::" in call_name
        target_id = call_name if qualified else f"{module_id}:{call_name}"
        confidence = EdgeConfidence.INFERRED if qualified else EdgeConfidence.CERTAIN
        edge = guard_call(
            CodeEdge(
                source_id=func_id,
                target_id=target_id,
                kind=EdgeKind.CALLS,
                confidence=confidence,
                location=make_location(call_node, file_path),
                attributes=(("bare_name", call_name),) if _BARE_NAME.fullmatch(call_name) else (),
            ),
            call_node,
            graph=graph,
            call_name=call_name,
        )
        extra = call_attributes(edge, call_node, graph)
        if not qualified or "::" in call_name:
            extra += wrapper_attributes(call_node, qualified=qualified)
        # Appending no attributes would copy an equal edge.
        graph.edges.append(replace(edge, attributes=(*edge.attributes, *extra)) if extra else edge)


_BARE_NAME = re.compile(r"[A-Za-z_]\w*")


def _get_function_name(node: Node) -> str:
    """Extract function name from a C++ function_definition.

    Handles nested declarator structures including
    function_declarator, pointer_declarator, and
    reference_declarator.
    """
    declarator = node.child_by_field_name("declarator")
    if declarator is None:
        return ""
    return _dig_identifier(declarator)


def _dig_identifier(node: Node) -> str:
    """Recursively dig through declarator nodes for the name."""
    if node.type in {"identifier", "type_identifier"}:
        return node_text(node)
    if node.type == "field_identifier":
        return node_text(node)
    if node.type in ("qualified_identifier", "scoped_identifier"):
        # Error recovery can put an entire pointer-returning declaration in a
        # qualified_identifier whose synthetic scope separator is missing.
        # Follow its real function declarator instead of naming the fragment.
        if _missing_qualifier(node):
            name = node.child_by_field_name("name")
            return _dig_identifier(name) if name is not None else ""
        return node_text(node)
    declarator = node.child_by_field_name("declarator")
    if declarator is not None:
        return _dig_identifier(declarator)
    for child in node.children:
        if child.type in ("identifier", "field_identifier"):
            return node_text(child)
    for child in node.children:
        result = _dig_identifier(child)
        if result:
            return result
    return ""


def _missing_qualifier(node: Node) -> bool:
    return node.type in {"qualified_identifier", "scoped_identifier"} and any(
        child.is_missing and child.type == "::" for child in node.children
    )


def _extract_parameters(node: Node) -> list[Parameter]:
    """Extract parameters from a C++ function definition."""
    declarator = node.child_by_field_name("declarator")
    func_decl = _find_func_declarator(declarator)
    if func_decl is None:
        return []

    params_node = func_decl.child_by_field_name("parameters")
    if params_node is None:
        return []

    params: list[Parameter] = []
    for child in params_node.children:
        if child.type == "parameter_declaration":
            param = _parse_param_declaration(child)
            if param is not None:
                params.append(param)
    return params


def _find_func_declarator(node: Node | None) -> Node | None:
    """Find the function_declarator inside a declarator chain."""
    if node is None:
        return None
    if node.type in {"function_declarator", "lambda_declarator"}:
        return node
    declarator = node.child_by_field_name("declarator")
    if declarator is not None:
        return _find_func_declarator(declarator)
    for child in node.children:
        if child.type == "function_declarator":
            return child
    return None


def _fixed_limit(root: Node, unit: CodeUnit) -> int | None:
    """Count all syntactic parameters, including unnamed and defaulted ones."""
    loc = unit.location
    if loc.start_col is None or loc.end_col is None:
        return None
    node = root.named_descendant_for_point_range(
        (loc.start_line - 1, loc.start_col), (loc.end_line - 1, loc.end_col)
    )
    if node is None:
        return None
    return fixed_parameter_count(node)


def fixed_parameter_count(node: Node) -> int | None:
    """Include unnamed parameters when checking a fixed C++ signature."""
    if node.type != "function_definition" or signature_for(node) is not None:
        return None
    decl = _find_func_declarator(node.child_by_field_name("declarator"))
    params = decl.child_by_field_name("parameters") if decl else None
    if params is None or params.has_error or b"..." in (params.text or b""):
        return None
    parameters = [p for p in params.named_children if p.type != "comment"]
    if any(
        p.type not in {"parameter_declaration", "optional_parameter_declaration"}
        for p in parameters
    ):
        return None
    return 0 if len(parameters) == 1 and parameters[0].text == b"void" else len(parameters)


def _guard_excess_arguments(graph: CodeGraph, root: Node) -> None:
    """A missing class or namespace boundary can make an unrelated overload look unique."""
    counts = {
        (site.caller_id, site.location): len(site.arguments)
        for site in graph.call_sites.values()
        if site.execution == "call"
        and site.arguments
        and not set(site.gaps) - {"source_parse_errors"}
        and all(arg.kind == "positional" and "..." not in arg.expression for arg in site.arguments)
    }
    limits: dict[str, int | None] = {}
    for index, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS:
            continue
        count = counts.get((edge.source_id, edge.location))
        target = graph.nodes.get(edge.target_id)
        if (
            not count
            or target is None
            or target.kind != NodeKind.FUNCTION
            or count <= len(target.parameters)
        ):
            continue
        attrs = dict(edge.attributes)
        name = attrs.get("cpp_qualified_name", attrs.get("bare_name"))
        if not isinstance(name, str) or attrs.get("binding_blocked"):
            continue
        if target.id not in limits:
            limits[target.id] = _fixed_limit(root, target)
        limit = limits[target.id]
        if limit is not None and count > limit:
            graph.edges[index] = replace(
                edge,
                target_id=name,
                confidence=EdgeConfidence.UNCERTAIN,
                attributes=(*edge.attributes, ("binding_blocked", True)),
            )


def _parse_param_declaration(node: Node) -> Parameter | None:
    """Parse a parameter_declaration into a Parameter."""
    type_node = node.child_by_field_name("type")
    type_name = node_text(type_node) if type_node else None
    type_ref = TypeRef(name=type_name) if type_name else None

    decl = node.child_by_field_name("declarator")
    if decl is not None:
        name = _dig_identifier(decl)
        if name:
            return Parameter(name=name, type_ref=type_ref)

    return None


def _extract_return_type(node: Node) -> TypeRef | None:
    """Extract return type from a C++ function definition."""
    type_node = node.child_by_field_name("type")
    if type_node is None:
        return None
    text = node_text(type_node)
    if text:
        return TypeRef(name=text)
    return None


def _extract_docstring(node: Node) -> str | None:
    """Extract a doc comment preceding a function or class.

    Looks for /** ... */ or /// style comments immediately
    before the node.
    """
    prev = node.prev_named_sibling
    if prev is None or prev.type != "comment":
        return None
    text = node_text(prev)
    if text.startswith("/**") or text.startswith("///"):
        return _clean_cpp_docstring(text)
    return None


def _clean_cpp_docstring(text: str) -> str:
    """Strip C++ doc-comment delimiters."""
    if text.startswith("/**"):
        text = text[3:]
        if text.endswith("*/"):
            text = text[:-2]
    elif text.startswith("///"):
        text = text[3:]
    return text.strip()


def _extract_include(node: Node, graph: CodeGraph) -> None:
    """Extract #include directives as dependencies."""
    for child in node.children:
        if child.type in ("string_literal", "system_lib_string"):
            path = node_text(child)
            path = path.strip('"').strip("<").strip(">")
            if path and path not in graph.dependencies:
                graph.dependencies.append(path)
            return


def _extract_deferred_callables(
    body: Node,
    boundaries: list[Node],
    file_path: str,
    module_id: str,
    func_id: str,
    graph: CodeGraph,
    *,
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
) -> None:
    deferred_nodes = (
        walk_owned(body, boundaries=_DEFERRED_BOUNDARIES)
        if body.type in _DEFERRED_BOUNDARIES
        else boundaries
    )
    for deferred in deferred_nodes:
        if deferred.type == "lambda_expression":
            _extract_function(
                deferred,
                file_path,
                module_id,
                func_id,
                graph,
                name_override=(
                    f"$lambda@{deferred.start_point.row + 1}_{deferred.start_point.column}"
                ),
            )
            if _unevaluated(deferred):
                continue
            _collect_captures(deferred, file_path, branches, exception_types, calls)
            if (
                deferred.parent is not None
                and deferred.parent.type == "call_expression"
                and deferred.parent.child_by_field_name("function") == deferred
            ):
                calls.append(
                    (
                        f"{func_id}.$lambda@{deferred.start_point.row + 1}_"
                        f"{deferred.start_point.column}",
                        deferred.parent,
                    )
                )
        elif deferred.type in {"class_specifier", "struct_specifier"}:
            _visit_top_level_node(deferred, file_path, module_id, None, graph)


def _function_body(
    node: Node, file_path: str
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    body = node.child_by_field_name("body")
    branches: list[BranchInfo] = []
    exceptions: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    if body is not None:
        collect_body_info(
            body,
            file_path,
            _BRANCH_NODE_TYPES,
            "call_expression",
            _THROW_TYPES,
            branches,
            exceptions,
            calls,
            skip_types=frozenset(
                {"lambda_expression", "class_specifier", "struct_specifier", "function_definition"}
            ),
            named_types=True,
        )
    return branches, exceptions, calls


def _function_unit(
    node: Node,
    file_path: str,
    *,
    func_id: str,
    func_name: str,
    kind: NodeKind,
    generic_node: Node | None,
) -> tuple[CodeUnit, list[tuple[str, Node]]]:
    signature = signature_for(node)
    branches, exception_types, calls = _function_body(node, file_path)

    complexity = compute_complexity(branches)
    location = make_location(node, file_path)
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=kind,
        location=location,
        parameters=signature.parameters
        if signature is not None
        else tuple(_extract_parameters(node)),
        return_type=signature.return_type if signature is not None else _extract_return_type(node),
        exception_types=tuple(exception_types),
        type_parameters=extract_type_parameters(generic_node or node),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        docstring=docstring,
        attributes=(
            (
                "internal_linkage",
                _internal_linkage(node, func_id)
                or (
                    signature is not None
                    and signature.internal_linkage
                    and kind == NodeKind.FUNCTION
                ),
            ),
            *signature_attributes(node),
        ),
    )
    if node.type == "lambda_expression" and _unevaluated(node):
        # Preserve ownership of nested syntax without adding a deferred call
        # for a closure the enclosing expression never creates.
        unit = replace(unit, attributes=(*unit.attributes, ("cpp_unevaluated_creation", True)))
    declarator = node.child_by_field_name("declarator")
    if declarator is not None and _missing_qualifier(declarator):
        unit = replace(unit, attributes=(*unit.attributes, ("cpp_declarator_recovered", True)))
    return unit, calls


_TYPE_EXTRACTORS = {
    "namespace_definition": _extract_namespace,
    "class_specifier": _extract_class,
    "struct_specifier": _extract_struct,
    "enum_specifier": _extract_enum,
}


_function_with_boundaries = with_body_boundaries(_function_unit)


def _internal_linkage(node: Node, func_id: str) -> bool:
    return (
        ".$anonymous" in func_id
        or ":$anonymous" in func_id
        or any(
            c.type == "storage_class_specifier" and node_text(c) == "static"
            for c in node.named_children
        )
    )


def _collect_captures(
    deferred: Node,
    file_path: str,
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
) -> None:
    captures = deferred.child_by_field_name("captures")
    if captures is not None:
        collect_body_info(
            captures,
            file_path,
            _BRANCH_NODE_TYPES,
            "call_expression",
            _THROW_TYPES,
            branches,
            exception_types,
            calls,
            named_types=True,
        )
