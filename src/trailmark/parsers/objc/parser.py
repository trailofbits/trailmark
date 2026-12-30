"""Objective-C language parser using tree-sitter.

Handles both pure Objective-C (``.m``) and Objective-C++ (``.mm``) files.
Extracts:

- Top-level C functions (``function_definition``).
- Class interfaces (``@interface ... @end``) and their method signatures.
- Protocol declarations and explicitly adopted protocols.
- Class implementations (``@implementation ... @end``) and their bodies.
- Category interfaces/implementations (treated as extensions of the base
  class).
- Imports (``#import``/``#include``).

Objective-C method names are selectors — the compiler-visible name for
``- (BOOL)login:(NSString *)user password:(NSString *)pw`` is
``login:password:``. We use that full selector as the ``name`` so that
overloads with the same first keyword but different argument labels
don't collide in node IDs.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

from tree_sitter import Node, Parser, Tree
from tree_sitter_language_pack import get_language

from trailmark.models._parsing import ObjCVisibility
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    Attribute,
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    SourceLocation,
    TypeRef,
)
from trailmark.parsers._binding_index import binding_scope
from trailmark.parsers._bindings import guard_call
from trailmark.parsers._c_conditional_guards import (
    collect_guarded_evidence,
    conditional_children,
    conditional_type_id,
    conditional_types,
    enclosing_arms,
)
from trailmark.parsers._c_conditional_recovery import (
    mark_conditional_calls,
    recover_conditional_profiles,
)
from trailmark.parsers._c_headers import HeaderSources
from trailmark.parsers._c_signature_macros import (
    recover_signature_macros,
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
    first_child_by_type,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
    planned_root,
    planned_source,
)
from trailmark.parsers._declarations import add_callable, add_type, callable_scope
from trailmark.parsers._nesting import bounded_nesting
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.c._macros import DeclarationMacros
from trailmark.parsers.c.parser import _extract_parameters, visit_c_declaration
from trailmark.parsers.objc._enum_macros import EnumMacro, point, recover_enum_macros
from trailmark.parsers.objc._functions import block_parameters, function_attributes
from trailmark.parsers.objc._implementation_macros import recover_implementation_macros
from trailmark.parsers.objc._nullability import parse_nullability_regions
from trailmark.parsers.objc._receivers import (
    bind_ivar_messages,
    link_calls,
    message_receiver,
    record_class,
)
from trailmark.parsers.objc._type_relationships import collect_bases, link_bases, protocol_name

_EXTENSIONS = (".m", ".mm", ".h")

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "for_statement",
        "while_statement",
        "do_statement",
        "switch_statement",
        "case_statement",
    }
)

_THROW_TYPES = frozenset({"throw_statement"})


class ObjCParser:
    """Parses Objective-C source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "objc"

    def __init__(self) -> None:
        self._parser = Parser(get_language("objc"))

    @binding_scope
    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse one file, retaining bounded conditional owner alternatives."""
        source = Path(file_path).read_bytes()
        original = self._parser.parse(source)
        # Use the file as the lookup root so only its own definitions can expand.
        headers = HeaderSources(Path(file_path), Parser(self._parser.language))
        macros = DeclarationMacros(original.root_node, file_path, headers)

        def parse_view(tree: Tree, view: bytes) -> tuple[CodeGraph, Tree]:
            return self._parse_view(
                file_path, view, tree, original=original, physical=source, macros=macros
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
        macros: DeclarationMacros,
    ) -> tuple[CodeGraph, Tree]:
        tree, nullability_regions = parse_nullability_regions(self._parser, source, tree)
        tree, enum_macros = recover_enum_macros(self._parser, source, tree)
        tree, method_markers = recover_implementation_macros(self._parser, source, tree)
        tree, trailing_markers = recover_trailing_annotations(self._parser, source, tree)
        trailing_markers = (*method_markers, *trailing_markers)
        tree, signatures = recover_signature_macros(
            self._parser, source, tree, path=file_path, language="objc", expand=macros.expand_object
        )
        graph = CodeGraph(language="objc", root_path=file_path)
        module_id = module_id_from_path(file_path)
        preserve_original = bool(
            enum_macros or trailing_markers or signatures or source != physical
        )
        if preserve_original:
            add_module_node(original.root_node, file_path, module_id, graph)
        with signature_scope(signatures), conditional_types(tree.root_node, physical):
            with callable_scope(graph):
                _visit_module(tree.root_node, file_path, module_id, graph, macros)
                _add_enum_macros(graph, module_id, file_path, source, enum_macros)
            if preserve_original:
                unit = graph.nodes[module_id]
                graph.nodes[module_id] = replace(
                    unit, location=make_location(original.root_node, file_path)
                )
            if trailing_markers:
                record_declaration_markers(graph, module_id, trailing_markers)
            if nullability_regions:
                unit = graph.nodes[module_id]
                graph.nodes[module_id] = replace(
                    unit,
                    attributes=(
                        *unit.attributes,
                        ("objc_nullability_regions", nullability_regions),
                    ),
                )
            _bind_self_messages(graph)
            bind_ivar_messages(graph)
            pending = collect_bases(tree.root_node, module_id, graph)
            collect_guarded_evidence(
                tree.root_node, file_path, graph, source=physical, pending_bases=pending
            )
            if planned_root() is None:
                link_bases(graph)
        return graph, tree

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all Objective-C source files under dir_path."""
        return parse_directory(
            self.parse_file,
            "objc",
            dir_path,
            _EXTENSIONS,
            link_calls=_link_objc_calls,
            parser_factory=ObjCParser,
        )


def _link_objc_calls(graph: CodeGraph) -> None:
    link_bases(graph)
    link_calls(graph)
    mark_conditional_calls(graph)


def _add_enum_macros(
    graph: CodeGraph, module_id: str, path: str, source: bytes, macros: Sequence[EnumMacro]
) -> None:
    for fact in macros:
        start, end = point(source, fact.start), point(source, fact.end)
        unit = CodeUnit(
            id=f"{module_id}:{fact.name}",
            name=fact.name,
            kind=NodeKind.ENUM,
            location=SourceLocation(path, start[0] + 1, end[0] + 1, start[1], end[1]),
            attributes=(("objc_enum_macro", fact.macro),),
        )
        add_type(graph, unit)
        add_contains_edge(graph, module_id, unit.id)


def _visit_module(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    macros: DeclarationMacros,
) -> None:
    add_module_node(root, file_path, module_id, graph)
    graph._parse_state.objc_visibility[module_id] = ObjCVisibility()
    for child in root.children:
        _visit_top_level_node(child, file_path, module_id, graph, macros)


def _visit_top_level_node(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    macros: DeclarationMacros,
) -> None:
    if child.type == "function_definition":
        _extract_c_function(child, file_path, module_id, graph, macros)
    elif child.type == "class_declaration":
        # A forward declaration introduces the class name, without supplying a method.
        scope = graph._parse_state.objc_visibility[module_id]
        for name in child.named_children:
            if name.type == "identifier":
                scope.classes.setdefault(
                    node_text(name), (name.start_point.row + 1, name.start_point.column)
                )
    elif child.type == "class_interface":
        _extract_class_interface(child, file_path, module_id, graph)
    elif child.type == "class_implementation":
        _extract_class_implementation(child, file_path, module_id, graph)
    elif child.type == "protocol_declaration":
        _extract_protocol(child, file_path, module_id, graph)
    elif child.type == "category_interface":
        _extract_class_interface(child, file_path, module_id, graph)
    elif child.type == "category_implementation":
        _extract_class_implementation(child, file_path, module_id, graph)
    elif child.type == "preproc_include":
        _extract_import(child, module_id, graph)
    elif child.type in {
        "preproc_if",
        "preproc_ifdef",
        "preproc_else",
        "preproc_elif",
        "preproc_elifdef",
        "ERROR",
    }:
        for nested in child.children:
            _visit_top_level_node(nested, file_path, module_id, graph, macros)
    else:
        visit_c_declaration(child, file_path, module_id, graph)


@bounded_nesting
def _extract_c_function(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    macros: DeclarationMacros,
) -> None:
    """Extract a top-level C function such as `int main(...)`."""
    signature = signature_for(node)
    wrapper = macros.signature(node) if signature is None else None
    if signature is not None:
        # Complete signature recovery already tracks these names in signature_scope.
        func_name = signature.name
        params = signature.parameters
        return_type = signature.return_type
        macro_parameters: frozenset[str] = frozenset()
    else:
        func_name = wrapper.name if wrapper is not None else _c_function_name(node)
        if not func_name:
            return
        expanded = (
            wrapper.declaration if wrapper is not None else macros.parameter_declaration(node)
        )
        params = _extract_parameters(expanded if expanded is not None else node)
        return_type = _extract_c_return_type(wrapper.declaration if wrapper is not None else node)
        # List macros and wrappers leave no parameter names in the physical tree.
        macro_parameters = (
            frozenset(p.name for p in params) if expanded is not None else frozenset()
        )
    func_id = f"{module_id}:{func_name}"
    body = node.child_by_field_name("body")

    branches, exception_types, calls = _collect_func_body(body, file_path)
    complexity = compute_complexity(branches)

    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=NodeKind.FUNCTION,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        attributes=function_attributes(node, func_name, wrapper),
    )
    func_id = add_callable(graph, unit)
    add_contains_edge(graph, module_id, func_id)
    _add_blocks(body, file_path, func_id, graph, macro_parameters)
    _add_call_edges(calls, func_id, file_path, graph, macro_parameters)


def _c_function_name(node: Node) -> str:
    """Extract the function name from a function_definition."""
    declarator = node.child_by_field_name("declarator")
    if declarator is None:
        return ""
    return _find_function_identifier(declarator)


def _find_function_identifier(node: Node) -> str:
    """Recursively find the first identifier inside a declarator chain."""
    if node.type == "identifier":
        return node_text(node)
    for child in node.children:
        name = _find_function_identifier(child)
        if name:
            return name
    return ""


def _extract_protocol(node: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    """A protocol and a class can share a name, even in the same file."""
    name = _first_identifier_text(node)
    if not name:
        return
    owner = conditional_type_id(node, f"{module_id}:{protocol_name(name)}")
    if owner not in graph.nodes:
        graph.nodes[owner] = CodeUnit(
            id=owner,
            name=name,
            kind=NodeKind.INTERFACE,
            location=make_location(node, file_path),
            attributes=(("objc_protocol", True),),
        )
        add_contains_edge(graph, module_id, owner)
    _extract_signatures(node, file_path, owner, graph)


def _extract_class_interface(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Create a class node and attach its method declarations."""
    class_name = _first_identifier_text(node)
    if not class_name:
        return
    class_id = conditional_type_id(node, f"{module_id}:{class_name}")
    if class_id not in graph.nodes:
        graph.nodes[class_id] = CodeUnit(
            id=class_id,
            name=class_name,
            kind=NodeKind.CLASS,
            location=make_location(node, file_path),
        )
        add_contains_edge(graph, module_id, class_id)

    _extract_signatures(node, file_path, class_id, graph)
    record_class(node, class_id, graph)


def _extract_class_implementation(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Create/reuse a class node and attach its method definitions."""
    class_name = _first_identifier_text(node)
    if not class_name:
        return
    class_id = conditional_type_id(node, f"{module_id}:{class_name}")
    if class_id not in graph.nodes:
        graph.nodes[class_id] = CodeUnit(
            id=class_id,
            name=class_name,
            kind=NodeKind.CLASS,
            location=make_location(node, file_path),
        )
        add_contains_edge(graph, module_id, class_id)

    category = node.child_by_field_name("category") is not None
    for method in _implementation_methods(node):
        _extract_method_definition(method, file_path, class_id, graph, category=category)
    record_class(node, class_id, graph)


def _implementation_methods(node: Node) -> Iterator[Node]:
    """Expose recognized method definitions through conditional wrappers only."""
    pending = list(reversed(node.named_children))
    while pending:
        child = pending.pop()
        if child.type == "method_definition":
            yield child
        elif child.type in {
            "implementation_definition",
            "preproc_if",
            "preproc_ifdef",
            "preproc_elif",
            "preproc_elifdef",
            "preproc_else",
        }:
            pending.extend(reversed(child.named_children))


def _extract_signatures(node: Node, path: str, owner: str, graph: CodeGraph) -> None:
    """Keep separate declarations for a selector written in competing arms."""
    groups: dict[str, dict[int, tuple[Node, str, bool]]] = {}
    for child in conditional_children(node):
        qualified = child.type == "qualified_protocol_interface_declaration"
        optional = qualified and first_child_by_type(child, "@optional") is not None
        for method in conditional_children(child) if qualified else (child,):
            if method.type != "method_declaration" or not (selector := _objc_selector(method)):
                continue
            base = _method_id(method, owner, selector)
            arm = next(enclosing_arms(method.start_point.row + 1), 0)
            groups.setdefault(base, {}).setdefault(arm, (method, selector, optional))
    for base, arms in groups.items():
        for method, selector, optional in arms.values():
            line, col = method.start_point
            key = base if len(arms) == 1 else f"{base}@{line + 1}_{col}"
            _extract_method_signature(method, path, owner, graph, key, selector, optional)


def _extract_method_signature(
    node: Node,
    file_path: str,
    class_id: str,
    graph: CodeGraph,
    method_id: str,
    selector: str,
    optional: bool,
) -> None:
    """Add a method node for an interface or protocol declaration without a body."""
    if method_id in graph.nodes:
        return
    attributes: list[Attribute] = [("objc_method_definition", False)]
    if graph.nodes[class_id].kind == NodeKind.INTERFACE:
        attributes.append(("executable", False))
        if optional:
            attributes.append(("objc_optional", True))
    params = _extract_objc_parameters(node)
    return_type = _extract_objc_return_type(node)
    graph.nodes[method_id] = CodeUnit(
        id=method_id,
        name=selector,
        kind=NodeKind.METHOD,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        cyclomatic_complexity=1,
        attributes=tuple(attributes),
    )
    add_contains_edge(graph, class_id, method_id)


@bounded_nesting
def _extract_method_definition(
    node: Node,
    file_path: str,
    class_id: str,
    graph: CodeGraph,
    *,
    category: bool,
) -> None:
    """Replace or add a method node with its implementation body."""
    selector = _objc_selector(node)
    if not selector:
        return
    method_id = _method_id(node, class_id, selector)
    if category:
        graph._parse_state.objc_visibility[class_id.split(":", 1)[0]].category_methods.add(
            method_id
        )
    params = _extract_objc_parameters(node)
    return_type = _extract_objc_return_type(node)
    body = first_child_by_type(node, "compound_statement")

    branches, exception_types, calls = _collect_func_body(body, file_path)
    complexity = compute_complexity(branches)

    # Replace any prior interface-only entry so the definition with a body wins.
    previous = graph.nodes.get(method_id)
    count = dict(previous.attributes).get("objc_definition_count") if previous else None
    definition_count = count if isinstance(count, int) else 0
    unit = CodeUnit(
        id=method_id,
        name=selector,
        kind=NodeKind.METHOD,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        attributes=(
            ("objc_method_definition", True),
            ("objc_definition_count", definition_count + 1),
        ),
    )
    signature = previous is not None and not dict(previous.attributes).get("objc_method_definition")
    if signature:
        # Keep the existing containment edge when replacing a bodyless signature.
        del graph.nodes[method_id]
    method_id = add_callable(graph, unit)
    if not signature:
        add_contains_edge(graph, class_id, method_id)
    _add_blocks(body, file_path, method_id, graph)
    _add_call_edges(calls, method_id, file_path, graph)


def _objc_selector(node: Node) -> str:
    """Reconstruct the Objective-C selector for a method node.

    Walks the direct children collecting identifiers and method_parameters
    in order. With K parameters, a selector looks like
    ``key1:key2:...:keyK:``; a zero-parameter selector is just ``key``.
    """
    parts: list[str] = []
    keyword = ""
    for child in node.children:
        if child.type == "identifier" and not keyword:
            keyword = node_text(child)
        elif child.type == "method_parameter":
            # An empty keyword still contributes a colon, as in send::.
            parts.append(keyword + ":")
            keyword = ""
    return "".join(parts) if parts else keyword


def _extract_objc_parameters(node: Node) -> list[Parameter]:
    """Extract method parameters from a method_declaration/method_definition."""
    params: list[Parameter] = []
    for child in node.children:
        if child.type == "method_parameter":
            _extract_objc_param(child, params)
    return params


def _extract_objc_param(decl: Node, params: list[Parameter]) -> None:
    """Extract one Objective-C method parameter."""
    name = ""
    type_ref: TypeRef | None = None
    for child in decl.children:
        if child.type == "method_type":
            type_ref = _type_from_method_type(child)
        elif child.type == "identifier":
            name = node_text(child)
    if name:
        params.append(Parameter(name=name, type_ref=type_ref))


def _extract_objc_return_type(node: Node) -> TypeRef | None:
    """The first method_type child is the return type (wraps the result type)."""
    for child in node.children:
        if child.type == "method_type":
            return _type_from_method_type(child)
    return None


def _type_from_method_type(node: Node) -> TypeRef | None:
    """Extract a TypeRef from a (type_name) wrapper."""
    for child in node.children:
        if child.type == "type_name":
            return TypeRef(name=node_text(child).strip())
    return None


def _extract_c_return_type(node: Node) -> TypeRef | None:
    """The type siblings before the declarator form the return type."""
    for child in node.children:
        if child.type in {"primitive_type", "type_identifier", "sized_type_specifier"}:
            return TypeRef(name=node_text(child))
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
            skip_types=frozenset({"block_literal"}),
        )
        for message in walk_owned(
            body, root_is_owner=False, boundaries=frozenset({"block_literal"})
        ):
            if message.type == "message_expression":
                selector = "".join(
                    node_text(child)
                    for index, child in enumerate(message.children)
                    if child.type == ":" or message.field_name_for_child(index) == "method"
                )
                receiver = message.child_by_field_name("receiver")
                calls.append(
                    (
                        f"[{node_text(receiver) if receiver is not None else '?'} {selector}]",
                        message,
                    )
                )
        calls.sort(key=lambda call: call[1].start_byte)
    return branches, exception_types, calls


def _add_call_edges(
    calls: list[tuple[str, Node]],
    source_id: str,
    file_path: str,
    graph: CodeGraph,
    macro_parameters: frozenset[str] = frozenset(),
) -> None:
    for call_name, call_node in calls:
        message = call_node.type == "message_expression"
        confidence = (
            EdgeConfidence.UNCERTAIN
            if message
            else EdgeConfidence.CERTAIN
            if "." not in call_name
            else EdgeConfidence.INFERRED
        )
        module_id = source_id.split(":", 1)[0]
        target_id = f"{module_id}:{call_name}" if call_name.isidentifier() else call_name
        attributes = (
            (
                ("binding_blocked", True),
                ("objc_selector", call_name.rsplit(" ", 1)[-1].removesuffix("]")),
            )
            if message
            else ()
        )
        edge = CodeEdge(
            source_id=source_id,
            target_id=target_id,
            kind=EdgeKind.CALLS,
            confidence=confidence,
            location=make_location(call_node, file_path),
            attributes=attributes,
        )
        receiver = message_receiver(call_node) if message else None
        if receiver is not None and receiver not in macro_parameters:
            edge = replace(edge, attributes=(*edge.attributes, ("objc_bare_receiver", receiver)))
        graph.edges.append(
            guard_call(
                edge,
                call_node,
                graph=graph,
            )
        )


def _extract_import(node: Node, module_id: str, graph: CodeGraph) -> None:
    """Extract `#import <...>` / `#include "..."` dependencies."""
    for child in node.children:
        if child.type in {"system_lib_string", "string_literal"}:
            raw = node_text(child).strip('<>"')
            dep = raw.rsplit("/", 1)[-1].removesuffix(".h")
            if dep and dep not in graph.dependencies:
                graph.dependencies.append(dep)
            # Only earlier, direct imports of a selected local header prove visibility.
            if (
                child.type == "string_literal"
                and raw.endswith(".h")
                and node.parent is not None
                and node.parent.type == "translation_unit"
                and (target := planned_source(str(Path(graph.root_path).parent / raw)))
                and target[1] == "objc"
            ):
                scope = graph._parse_state.objc_visibility[module_id]
                scope.imports.setdefault(target[0], node.start_point.row + 1)


def _first_identifier_text(node: Node) -> str:
    """Return the text of the first `identifier` child."""
    for child in node.children:
        if child.type == "identifier":
            return node_text(child)
    return ""


def _method_id(node: Node, owner: str, selector: str) -> str:
    # Instance selectors retain their historical IDs; class dispatch has a + prefix.
    dispatch = "+" if any(c.type == "+" for c in node.children) else ""
    return f"{owner}.{dispatch}{selector}"


@bounded_nesting
def _add_blocks(
    body: Node | None,
    file_path: str,
    owner: str,
    graph: CodeGraph,
    macro_parameters: frozenset[str] = frozenset(),
) -> None:
    if body is None:
        return
    for block in walk_owned(body, root_is_owner=False, boundaries=frozenset({"block_literal"})):
        if block.type != "block_literal":
            continue
        name = f"$block@{block.start_point.row + 1}_{block.start_point.column}"
        ident = f"{owner}.{name}"
        nested_body = first_child_by_type(block, "compound_statement")
        branches, exceptions, calls = _collect_func_body(nested_body, file_path)
        graph.nodes[ident] = CodeUnit(
            id=ident,
            name=name,
            kind=NodeKind.FUNCTION,
            location=make_location(block, file_path),
            parameters=block_parameters(block),
            branches=tuple(branches),
            exception_types=tuple(exceptions),
            cyclomatic_complexity=compute_complexity(branches),
        )
        add_contains_edge(graph, owner, ident)
        _add_blocks(nested_body, file_path, ident, graph, macro_parameters)
        _add_call_edges(calls, ident, file_path, graph, macro_parameters)


def _bind_self_messages(graph: CodeGraph) -> None:
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    methods: dict[tuple[str, str, bool], list[str]] = {}
    definitions: dict[tuple[str, str, bool], list[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind == NodeKind.METHOD:
            key = (owners.get(unit.id, ""), unit.name, ".+" in unit.id)
            index = definitions if dict(unit.attributes).get("objc_method_definition") else methods
            index.setdefault(key, []).append(unit.id)
    # Multiple guarded signatures can describe one implementation.
    methods.update(definitions)
    graph.edges[:] = [_self_message_edge(edge, owners, methods) for edge in graph.edges]


def _self_message_edge(
    edge: CodeEdge,
    owners: dict[str, str],
    methods: dict[tuple[str, str, bool], list[str]],
) -> CodeEdge:
    selector = dict(edge.attributes).get("objc_selector")
    if not isinstance(selector, str) or not edge.target_id.startswith("[self "):
        return edge
    candidates = methods.get((owners.get(edge.source_id, ""), selector, ".+" in edge.source_id), [])
    if len(candidates) != 1:
        return edge
    attributes = dict(edge.attributes)
    attributes["binding_blocked"] = False
    return replace(
        edge,
        target_id=candidates[0],
        confidence=EdgeConfidence.INFERRED,
        attributes=tuple(attributes.items()),
    )
