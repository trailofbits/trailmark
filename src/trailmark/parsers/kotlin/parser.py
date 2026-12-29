"""Kotlin language parser using tree-sitter.

Targets Kotlin source used in Android apps, Spring backends, and Ktor
services. Extracts:

- Top-level functions (``fun main()``, ``suspend fun fetch(...)``).
- Classes, interfaces, data classes, objects, enum classes.
- Methods declared inside ``class_body``.
- Parameters (``function_value_parameters`` → ``parameter``).
- Return types from the type node that follows ``:`` on the signature.
- Imports (``import_header``).

Throw expressions retain source evidence and constructor type hints.

"""

from __future__ import annotations

from functools import partial
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    Attribute,
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    TypeParameter,
    TypeRef,
)
from trailmark.parsers._binding_index import binding_scope
from trailmark.parsers._bindings import guard_call
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    collect_body_info,
    compute_complexity,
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
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.kotlin._bases import collect_bases
from trailmark.parsers.kotlin._dispatch import KotlinCalls
from trailmark.parsers.kotlin._overloads import (
    argument_count,
    positional_arity,
    resolve_positional_overloads,
)

_EXTENSIONS = (".kt", ".kts")

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_expression",
        "when_expression",
        "when_entry",
        "for_statement",
        "while_statement",
        "do_while_statement",
        "catch_block",
    }
)

# See parser docstring — throw capture deferred.
_THROW_TYPES: frozenset[str] = frozenset()

# Kotlin types that can appear at parameter/return position.
_KOTLIN_TYPE_NODES = frozenset(
    {
        "user_type",
        "type_identifier",
        "nullable_type",
        "function_type",
        "parenthesized_type",
    }
)


class KotlinParser:
    """Parses Kotlin source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "kotlin"

    def __init__(self) -> None:
        self._parser = Parser(get_language("kotlin"))

    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single Kotlin file into a CodeGraph."""
        bases = NominalBases()
        calls = KotlinCalls()
        graph = self._parse_file(calls, bases, file_path)
        calls.link(graph)
        bases.link(graph)
        return graph

    @binding_scope
    def _parse_file(self, calls: KotlinCalls, bases: NominalBases, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="kotlin", root_path=file_path)
        module_id = module_id_from_path(file_path)
        with callable_scope(graph):
            _visit_module(tree.root_node, file_path, module_id, graph)
        bind_lexical_calls(graph)
        resolve_positional_overloads(graph)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        header = first_child_by_type(tree.root_node, "package_header")
        package = first_child_by_type(header, "identifier") if header else None
        namespace = node_text(package) if package else ""
        calls.collect(graph, tree.root_node, namespace)
        collect_bases(bases, graph, module_id, tree.root_node, namespace)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all Kotlin source files under dir_path."""
        bases = NominalBases()
        calls = KotlinCalls()

        def link(graph: CodeGraph) -> None:
            link_cross_file_calls(graph)
            calls.link(graph)
            bases.link(graph)

        return parse_directory(
            partial(self._parse_file, calls, bases),
            "kotlin",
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
    add_module_node(root, file_path, module_id, graph)
    for child in root.children:
        _visit_top_level_node(child, file_path, module_id, graph)


def _visit_top_level_node(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    if child.type == "function_declaration":
        _extract_function(child, file_path, module_id, module_id, graph)
    elif child.type == "class_declaration" or child.type == "object_declaration":
        _extract_class_like(child, file_path, module_id, graph)
    elif child.type == "import_list":
        for header in child.children:
            if header.type == "import_header":
                _extract_import(header, graph)


def _visibility(node: Node) -> tuple[Attribute, ...]:
    modifiers = first_child_by_type(node, "modifiers")
    visibility = first_child_by_type(modifiers, "visibility_modifier") if modifiers else None
    return (("kotlin_visibility", node_text(visibility)),) if visibility else ()


@bounded_nesting
def _extract_class_like(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    container_id: str | None = None,
) -> None:
    """Extract a Kotlin class / interface / data class / object."""
    name_node = first_child_by_type(node, "type_identifier")
    if name_node is None and node.type != "companion_object":
        return
    class_name = node_text(name_node) if name_node is not None else "Companion"
    class_id = f"{container_id}.{class_name}" if container_id else f"{module_id}:{class_name}"
    kind = _kotlin_class_kind(node)
    unit = CodeUnit(
        id=class_id,
        name=class_name,
        kind=kind,
        location=make_location(node, file_path),
        type_parameters=_declared_type_parameters(node),
        attributes=(
            (
                "incomplete_overload_scope",
                any(child.type == "delegation_specifier" for child in node.named_children)
                or any(
                    node_text(modifier) == "data"
                    for modifiers in node.named_children
                    if modifiers.type == "modifiers"
                    for modifier in modifiers.named_children
                ),
            ),
        )
        + _visibility(node)
        + ((("kotlin_object", node.type),) if node.type != "class_declaration" else ()),
    )
    add_type(graph, unit)
    add_contains_edge(graph, container_id or module_id, class_id)

    body = first_child_by_type(node, "class_body")
    if body is None:
        body = first_child_by_type(node, "enum_class_body")
    if body is None:
        return
    for member in body.children:
        if member.type == "function_declaration":
            _extract_function(member, file_path, module_id, class_id, graph)
        elif member.type in {"class_declaration", "object_declaration", "companion_object"}:
            _extract_class_like(member, file_path, module_id, graph, class_id)


def _kotlin_class_kind(node: Node) -> NodeKind:
    """Determine whether a declaration is a class/interface/enum/object."""
    has_data = False
    has_enum = False
    for child in node.children:
        if child.type == "interface":
            return NodeKind.INTERFACE
        if child.type == "object":
            return NodeKind.CLASS
        if child.type == "modifiers":
            for mod in child.children:
                if mod.type == "class_modifier":
                    modifier_text = node_text(mod)
                    if modifier_text == "data":
                        has_data = True
                    elif modifier_text == "enum":
                        has_enum = True
    if has_enum:
        return NodeKind.ENUM
    if has_data:
        # Data classes are still classes semantically; no separate kind.
        return NodeKind.CLASS
    return NodeKind.CLASS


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
    """Extract a Kotlin function (top-level or method)."""
    name_node = first_child_by_type(node, "simple_identifier")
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
    return_type = _type_after_colon(node)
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
        type_parameters=_declared_type_parameters(node),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        attributes=(("positional_arity", positional_arity(node)),) + _visibility(node),
    )
    return unit, calls, body


def _nested_functions(
    body: Node | None,
    file_path: str,
    module_id: str,
    func_id: str,
    graph: CodeGraph,
) -> None:
    if body is not None:
        for deferred in walk_owned(
            body,
            boundaries=frozenset(
                {
                    "function_declaration",
                    "lambda_literal",
                    "class_declaration",
                    "object_declaration",
                }
            ),
        ):
            if deferred.type in {"function_declaration", "lambda_literal"}:
                name = first_child_by_type(deferred, "simple_identifier")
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
    plist = first_child_by_type(node, "function_value_parameters")
    if plist is None:
        return []
    params: list[Parameter] = []
    for child in plist.children:
        if child.type == "parameter":
            _extract_single_param(child, params)
    return params


def _extract_single_param(decl: Node, params: list[Parameter]) -> None:
    """Extract one parameter's name and type."""
    name = ""
    type_ref: TypeRef | None = None
    for child in decl.children:
        if child.type == "simple_identifier" and not name:
            name = node_text(child)
        elif child.type in _KOTLIN_TYPE_NODES and type_ref is None:
            type_ref = TypeRef(name=node_text(child))
    if name:
        params.append(Parameter(name=name, type_ref=type_ref))


def _declared_type_parameters(node: Node) -> tuple[TypeParameter, ...]:
    """Read only this declaration's own type parameters and matching bounds."""
    parameters = first_child_by_type(node, "type_parameters")
    if parameters is None:
        return ()

    bounds: dict[str, list[TypeRef]] = {}
    if constraints := first_child_by_type(node, "type_constraints"):
        for constraint in constraints.named_children:
            if constraint.type != "type_constraint":
                continue
            name = first_child_by_type(constraint, "type_identifier")
            bound = _type_after_colon(constraint)
            if name and bound:
                bounds.setdefault(node_text(name), []).append(bound)

    result = []
    for parameter in parameters.named_children:
        if parameter.type != "type_parameter":
            continue
        name = first_child_by_type(parameter, "type_identifier")
        if name is None or name.is_missing:
            continue
        modifiers = first_child_by_type(parameter, "type_parameter_modifiers")
        variance = first_child_by_type(modifiers, "variance_modifier") if modifiers else None
        inline = _type_after_colon(parameter)
        extra = bounds.get(node_text(name), [])
        result.append(
            TypeParameter(
                name=node_text(name),
                constraints=(inline, *extra) if inline else tuple(extra),
                variance=node_text(variance) if variance else None,
            )
        )
    return tuple(result)


def _type_after_colon(node: Node) -> TypeRef | None:
    """Read a declared return type or an upper bound at this syntax level."""
    saw_colon = False
    for child in node.children:
        if child.type == ":":
            saw_colon = True
            continue
        if saw_colon and child.type in _KOTLIN_TYPE_NODES:
            return TypeRef(name=node_text(child))
        if child.type == "function_body":
            # Hit the body before any colon — no explicit return type.
            return None
    return None


def _collect_func_body(
    body: Node | None,
    file_path: str,
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    branches: list[BranchInfo] = []
    exception_types: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    if body is not None:
        collect_body_info(
            body,
            file_path,
            _BRANCH_NODE_TYPES,
            "call_expression",
            _THROW_TYPES,
            branches,
            exception_types,
            calls,
            skip_types=frozenset(
                {
                    "function_declaration",
                    "lambda_literal",
                    "class_declaration",
                    "object_declaration",
                }
            ),
        )
    return branches, exception_types, calls


def _add_call_edges(
    calls: list[tuple[str, Node]],
    source_id: str,
    file_path: str,
    graph: CodeGraph,
) -> None:
    for call_name, call_node in calls:
        confidence = EdgeConfidence.CERTAIN if "." not in call_name else EdgeConfidence.INFERRED
        attributes = (("bare_name", call_name),) if call_name.isidentifier() else ()
        count = argument_count(call_node)
        if count is not None:
            attributes += (("argument_count", count),)
        graph.edges.append(
            guard_call(
                CodeEdge(
                    source_id=source_id,
                    target_id=call_name,
                    kind=EdgeKind.CALLS,
                    confidence=confidence,
                    location=make_location(call_node, file_path),
                    attributes=attributes,
                ),
                call_node,
                graph=graph,
            )
        )


def _extract_import(node: Node, graph: CodeGraph) -> None:
    """Extract `import foo.bar.Baz` declarations as dependencies."""
    for child in node.children:
        if child.type == "identifier":
            raw = node_text(child)
            # Use the last segment for consistency with other parsers.
            dep = raw.rsplit(".", 1)[-1]
            if dep and dep not in graph.dependencies:
                graph.dependencies.append(dep)
