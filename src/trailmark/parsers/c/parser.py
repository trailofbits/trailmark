"""C language parser using tree-sitter."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    Attribute,
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    TypeRef,
)
from trailmark.parsers._binding_index import binding_scope, initialize_bindings
from trailmark.parsers._bindings import guard_call
from trailmark.parsers._c_conditional_guards import (
    collect_guarded_evidence,
    conditional_type_id,
    conditional_types,
)
from trailmark.parsers._c_signature_macros import (
    recover_signature_macros,
    signature_attributes,
    signature_for,
    signature_scope,
)
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    compute_complexity,
    link_cross_file_calls,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._declarations import add_callable, add_type, callable_scope
from trailmark.parsers._signature_types import link_signature_types
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.c._callbacks import resolve_constant_callbacks
from trailmark.parsers.c._calls import (
    grouped_identifier,
    ordinary_declaration,
    syntax_error_context,
    typedef_cast,
)
from trailmark.parsers.c._conditional import conditional_views
from trailmark.parsers.c._headers import HeaderSources
from trailmark.parsers.c._macros import DeclarationMacros, MacroSignature
from trailmark.parsers.c._recovery import recover_bodies
from trailmark.parsers.c._references import collect_function_references

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_statement",
        "for_statement",
        "while_statement",
        "do_statement",
        "case_statement",
        "conditional_expression",
    }
)

_EXTENSIONS = (".c", ".h")
_PREPROCESSOR_DIRECTIVE = re.compile(rb"(?m)^[ \t\f\v]*#[^\n]*|%:|\?\?=")
_DIAGNOSTIC_PRAGMA = re.compile(rb"^\s*#\s*pragma\s+GCC\s+diagnostic\b")

_C_TYPE_NODES = frozenset(
    {
        "type_identifier",
        "primitive_type",
        "sized_type_specifier",
    }
)


class CParser:
    """Parses C source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "c"

    def __init__(self) -> None:
        self._parser = Parser(get_language("c"))

    @binding_scope
    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single C file into a CodeGraph."""
        headers = HeaderSources(Path(file_path).parent, self._parser)
        return self._parse_file(file_path, headers)

    @binding_scope
    def _parse_file(self, file_path: str, headers: HeaderSources) -> CodeGraph:
        source, tree = headers.parse_file(Path(file_path))
        original = tree.root_node
        tree, recovered = recover_bodies(source, tree, self._parser)
        macros = DeclarationMacros(original, file_path, headers)
        tree, signatures = recover_signature_macros(
            self._parser, source, tree, path=file_path, language="c", expand=macros.expand_object
        )
        graph = CodeGraph(
            language="c",
            root_path=file_path,
            source_digests={file_path: sha256(source).hexdigest()},
        )
        module_id = module_id_from_path(file_path)
        resolve_casts = _has_resolved_preprocessing(source, original, headers, Path(file_path))
        with signature_scope(signatures), conditional_types(tree.root_node, source):
            with callable_scope(graph):
                add_module_node(original, file_path, module_id, graph)
                initialize_bindings(tree.root_node)
                for child in tree.root_node.children:
                    visit_c_declaration(
                        child,
                        file_path,
                        module_id,
                        graph,
                        macros=macros,
                        recovered=recovered,
                        resolve_casts=resolve_casts,
                    )
            resolve_constant_callbacks(tree.root_node, module_id, graph)
            if original.has_error:
                _recover_conditional_definitions(
                    source, file_path, module_id, graph, macros, self._parser
                )
            collect_function_references(tree.root_node, module_id, graph)
            link_signature_types(tree.root_node, module_id, graph)
            collect_guarded_evidence(tree.root_node, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all C files under dir_path into a merged graph."""
        headers = HeaderSources(Path(dir_path), self._parser)
        return parse_directory(
            lambda path: self._parse_file(path, headers),
            "c",
            dir_path,
            _EXTENSIONS,
            link_calls=lambda graph: link_cross_file_calls(
                graph, included_files=headers.included_files
            ),
        )


def _recover_conditional_definitions(
    source: bytes,
    path: str,
    module: str,
    graph: CodeGraph,
    macros: DeclarationMacros,
    parser: Parser,
) -> None:
    original = {unit.location for unit in graph.nodes.values() if unit.kind == NodeKind.FUNCTION}
    sites: dict[tuple[str, str, EdgeKind, object], tuple[CodeEdge, set[str]]] = {}
    limited = False
    for tree, profile, complete in conditional_views(source, parser):
        limited |= not complete
        recovered = CodeGraph(language="c", root_path=path)
        with callable_scope(recovered):
            initialize_bindings(tree.root_node)
            for node in walk_owned(tree.root_node, boundaries=frozenset({"function_definition"})):
                if node.type != "function_definition" or node.has_error:
                    continue
                if _find_func_declarator(node.child_by_field_name("declarator")) is None:
                    continue
                location = make_location(node, path)
                if location in original:
                    continue
                _extract_function(
                    node,
                    path,
                    module,
                    recovered,
                    macros=macros,
                    recovered=True,
                    resolve_casts=False,
                )
        renamed = {}
        for key, unit in recovered.nodes.items():
            existing = next(
                (
                    n
                    for n in graph.nodes.values()
                    if n.location == unit.location and n.kind == unit.kind
                ),
                None,
            )
            ident = existing.id if existing else key
            if existing is None and ident in graph.nodes:
                ident = f"{key}@{unit.location.start_line}:{unit.location.start_col}"
            renamed[key] = ident
            graph.nodes.setdefault(
                ident,
                replace(
                    unit,
                    id=ident,
                    attributes=(
                        *unit.attributes,
                        ("conditional_source", True),
                    ),
                ),
            )
        for edge in recovered.edges:
            edge = replace(
                edge,
                source_id=renamed.get(edge.source_id, edge.source_id),
                target_id=renamed.get(edge.target_id, edge.target_id),
            )
            key = (edge.source_id, edge.target_id, edge.kind, edge.location)
            sites.setdefault(key, (edge, set()))[1].add(profile)
    for edge, profiles in sites.values():
        graph.edges.append(
            replace(
                edge,
                confidence=EdgeConfidence.UNCERTAIN,
                attributes=(
                    *edge.attributes,
                    ("conditional_profiles", json.dumps(sorted(profiles))),
                ),
            )
        )
    if sites:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                "c",
                "c",
                graph.nodes[module].location,
                "syntax_recovery",
                "Recovered conditional function shells and call sites from bounded syntactic "
                "profiles; build feasibility and preprocessor control flow remain unknown",
            )
        )
    if limited:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                "c",
                "c",
                graph.nodes[module].location,
                "unsupported_syntax",
                "Conditional recovery stopped after at most 64 syntactic profiles; "
                "unvisited conditional source remains unknown",
            )
        )


def _has_resolved_preprocessing(
    source: bytes, root: Node, headers: HeaderSources, path: Path
) -> bool:
    """Allow GCC warning controls left in preprocessed files."""
    directives = _PREPROCESSOR_DIRECTIVE.finditer(source)
    if any(not _DIAGNOSTIC_PRAGMA.match(match[0]) for match in directives):
        return False
    return all(
        node.type == "preproc_call" and _DIAGNOSTIC_PRAGMA.match(node.text or b"")
        for node in headers.directives(root, path)
    )


_PREPROC_CONTAINER_TYPES = frozenset(
    {
        "preproc_if",
        "preproc_ifdef",
        "preproc_else",
        "preproc_elif",
        "preproc_elifdef",
        "ERROR",
    }
)


def visit_c_declaration(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    macros: DeclarationMacros | None = None,
    recovered: frozenset[int] = frozenset(),
    resolve_casts: bool = False,
) -> None:
    """Dispatch a single top-level C node."""
    if child.type == "function_definition":
        is_recovered = child.start_byte in recovered
        _extract_function(
            child,
            file_path,
            module_id,
            graph,
            macros=macros,
            recovered=is_recovered,
            resolve_casts=resolve_casts and not is_recovered,
        )
    elif child.type == "preproc_include":
        _extract_include(child, graph)
    elif child.type in ("type_definition", "declaration"):
        _extract_type_def(child, file_path, module_id, graph)
    elif child.type == "struct_specifier":
        _extract_struct(child, file_path, module_id, graph)
    elif child.type == "enum_specifier":
        _extract_enum(child, file_path, module_id, graph)
    elif child.type in _PREPROC_CONTAINER_TYPES:
        for nested in child.children:
            visit_c_declaration(
                nested,
                file_path,
                module_id,
                graph,
                macros=macros,
                recovered=recovered,
                resolve_casts=resolve_casts,
            )


def _extract_type_def(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract struct or enum from a type_definition or declaration."""
    typedef_name = _get_typedef_name(node)
    for child in node.children:
        if child.type == "struct_specifier":
            _extract_struct(
                child,
                file_path,
                module_id,
                graph,
                fallback_name=typedef_name,
            )
        elif child.type == "enum_specifier":
            _extract_enum(
                child,
                file_path,
                module_id,
                graph,
                fallback_name=typedef_name,
            )


def _get_typedef_name(node: Node) -> str | None:
    """Get the typedef alias name from a type_definition node."""
    for child in node.children:
        if child.type == "type_identifier":
            return node_text(child)
    return None


def _extract_struct(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    fallback_name: str | None = None,
) -> None:
    """Extract a struct definition."""
    name_node = node.child_by_field_name("name")
    struct_name = node_text(name_node) if name_node else fallback_name
    if not struct_name:
        return
    struct_id = conditional_type_id(node, f"{module_id}:{struct_name}")
    existing = graph.nodes.get(struct_id)
    location = make_location(node, file_path)

    unit = CodeUnit(
        id=struct_id,
        name=struct_name,
        kind=NodeKind.STRUCT,
        location=location,
        attributes=(
            (("declaration_only", True),) if node.child_by_field_name("body") is None else ()
        ),
    )
    add_type(graph, unit)
    if existing is None or existing.kind != NodeKind.STRUCT:
        add_contains_edge(graph, module_id, struct_id)


def _extract_enum(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    fallback_name: str | None = None,
) -> None:
    """Extract an enum definition."""
    name_node = node.child_by_field_name("name")
    enum_name = node_text(name_node) if name_node else fallback_name
    if not enum_name:
        return
    enum_id = conditional_type_id(node, f"{module_id}:{enum_name}")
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
    add_contains_edge(graph, module_id, enum_id)


@dataclass(frozen=True)
class _FunctionDeclaration:
    name: str
    node: Node
    wrapper: tuple[str, str] | None
    signature: MacroSignature | None

    @property
    def unresolved(self) -> bool:
        return self.wrapper is not None and self.signature is None


def _function_declaration(node: Node, macros: DeclarationMacros | None) -> _FunctionDeclaration:
    expanded = signature_for(node)
    signature = macros.signature(node) if macros is not None else None
    wrapper = macros.wrapper(node) if macros is not None else None
    declaration = signature.declaration if signature is not None else node
    name = (
        expanded.name
        if expanded is not None
        else (signature.name if signature is not None else _get_function_name(node))
    )
    if wrapper is not None and signature is None:
        name = f"{wrapper[0]}({wrapper[1]})"
    return _FunctionDeclaration(name, declaration, wrapper, signature)


def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    macros: DeclarationMacros | None = None,
    recovered: bool,
    resolve_casts: bool,
) -> None:
    """Extract one declaration and its own call occurrences."""
    declaration = _function_declaration(node, macros)
    if not declaration.name:
        return
    parameters = _declaration_parameters(node, declaration, macros)
    cast_shadows = (
        frozenset(parameter.name for parameter in parameters)
        if resolve_casts and not declaration.unresolved
        else None
    )
    branches, exceptions, calls = _body_info(
        node.child_by_field_name("body"), file_path, cast_shadows=cast_shadows
    )
    unit = _function_unit(
        node,
        file_path,
        module_id,
        declaration,
        parameters=parameters,
        branches=branches,
        exceptions=exceptions,
        recovered=recovered,
    )
    _record_diagnostics(node, file_path, graph, declaration.unresolved, recovered)
    func_id = add_callable(graph, unit)
    add_contains_edge(graph, module_id, func_id)
    for call_name, site in calls:
        # Keep the original spelling for macro forwarding. A closing parenthesis
        # after an identifier suppresses invocation of a function-like macro.
        target = call_name
        if call_name.startswith("(") and not recovered and not declaration.unresolved:
            name = grouped_identifier(site, resolve_casts=resolve_casts)
            if name is not None and (macros is None or not macros.blocks_grouped_call(site, name)):
                target = name
        edge = _call_edge(
            target,
            site,
            func_id,
            module_id,
            file_path,
            recovered=recovered,
            unknown_signature=declaration.unresolved,
        )
        forwarded = None
        if macros is not None and edge.confidence == EdgeConfidence.CERTAIN:
            forwarded = macros.forwarded_call(call_name, site)
            if forwarded is not None and macros.blocks_forwarding(site, forwarded):
                graph.edges.append(
                    replace(
                        edge,
                        target_id=call_name,
                        confidence=EdgeConfidence.UNCERTAIN,
                        attributes=(*edge.attributes, ("binding_blocked", True)),
                    )
                )
                continue
        if forwarded is not None:
            edge = replace(
                edge,
                target_id=f"{module_id}:{forwarded}",
                confidence=EdgeConfidence.INFERRED,
                attributes=(
                    *edge.attributes,
                    ("macro_wrapper", call_name),
                    ("expansion_alias", forwarded),
                ),
            )
        graph.edges.append(guard_call(edge, site, graph=graph, call_name=forwarded))


def _declaration_parameters(
    node: Node, declaration: _FunctionDeclaration, macros: DeclarationMacros | None
) -> tuple[Parameter, ...]:
    expanded = signature_for(node)
    if expanded is not None:
        return expanded.parameters
    return () if declaration.unresolved else tuple(_extract_parameters(declaration.node, macros))


def _function_unit(
    node: Node,
    path: str,
    module_id: str,
    declaration: _FunctionDeclaration,
    *,
    parameters: tuple[Parameter, ...],
    branches: list[BranchInfo],
    exceptions: list[TypeRef],
    recovered: bool,
) -> CodeUnit:
    expanded = signature_for(node)
    return_type = (
        expanded.return_type
        if expanded is not None
        else (None if declaration.unresolved else _extract_return_type(declaration.node))
    )
    return CodeUnit(
        id=f"{module_id}:{declaration.name}",
        name=declaration.name,
        kind=NodeKind.FUNCTION,
        location=make_location(node, path),
        parameters=parameters,
        return_type=return_type,
        exception_types=tuple(exceptions),
        cyclomatic_complexity=compute_complexity(branches),
        branches=tuple(branches),
        docstring=_extract_docstring(node),
        attributes=_function_attributes(node, declaration, recovered),
    )


def _grouped_result_calls(site: Node, parameters: frozenset[str]) -> list[tuple[str, Node]]:
    """Disambiguate (factory())(args) when C parses the producer as a function type."""
    descriptor = site.child_by_field_name("type")
    value = site.child_by_field_name("value")
    if (
        descriptor is None
        or value is None
        or value.type != "parenthesized_expression"
        or syntax_error_context(site)
    ):
        return []
    identifier = descriptor.child_by_field_name("type")
    abstract = descriptor.child_by_field_name("declarator")
    if (
        identifier is None
        or identifier.type != "type_identifier"
        or abstract is None
        or abstract.type != "abstract_function_declarator"
        or abstract.child_by_field_name("declarator") is not None
        or any(c not in (identifier, abstract) for c in descriptor.named_children if not c.is_extra)
    ):
        return []
    args = abstract.child_by_field_name("parameters")
    if args is None or any(not c.is_extra for c in args.named_children):
        return []
    name = node_text(identifier)
    if name in parameters:
        return []
    declaration = ordinary_declaration(site, name)
    if declaration is None or declaration.type not in {
        "function_declarator",
        "function_definition",
    }:
        return []
    enclosing = site.parent
    while enclosing is not None and enclosing.type != "function_definition":
        if enclosing.type in {"sizeof_expression", "alignof_expression", "generic_expression"}:
            return []
        enclosing = enclosing.parent
    function = _find_func_declarator(declaration)
    if (
        function is None
        or (callee := function.child_by_field_name("declarator")) is None
        or node_text(callee) != name
        or (params := function.child_by_field_name("parameters")) is None
        or [node_text(c) for c in params.named_children if not c.is_extra] not in ([], ["void"])
    ):
        return []
    # Both nodes span the original source exactly. The returned function pointer
    # has no proven target, even when the producer does.
    return [(name, descriptor), (f"({node_text(descriptor)})", site)]


def _body_info(
    body: Node | None, file_path: str, *, cast_shadows: frozenset[str] | None = None
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    branches: list[BranchInfo] = []
    exceptions: list[TypeRef] = []
    calls: list[tuple[str, Node]] = []
    if body is not None:
        for site in walk_owned(body):
            if site.type == "cast_expression" and cast_shadows is not None:
                calls.extend(_grouped_result_calls(site, cast_shadows))
            if site.type in _BRANCH_NODE_TYPES:
                condition = site.child_by_field_name("condition")
                branches.append(
                    BranchInfo(
                        location=make_location(site, file_path),
                        condition=node_text(condition) if condition is not None else site.type,
                    )
                )
            function = (
                site.child_by_field_name("function") if site.type == "call_expression" else None
            )
            if function is not None and not (
                cast_shadows is not None and typedef_cast(function, site, cast_shadows)
            ):
                calls.append((node_text(function), site))
        calls.sort(key=lambda call: call[1].start_byte)
    return branches, exceptions, calls


def _function_attributes(
    node: Node, declaration: _FunctionDeclaration, recovered: bool
) -> tuple[Attribute, ...]:
    expanded = signature_for(node)
    attributes: list[Attribute] = [
        (
            "internal_linkage",
            _static(node)
            or _static(declaration.node)
            or (expanded is not None and expanded.internal_linkage),
        ),
        *_macro_attributes(declaration),
    ]
    if expanded is not None:
        return (*attributes, *signature_attributes(node))
    if recovered or node.has_error or declaration.unresolved:
        attributes.append(("parse_incomplete", True))
    if recovered:
        attributes.append(("syntax_recovered", True))
    return tuple(attributes)


def _static(node: Node) -> bool:
    return any(
        child.type == "storage_class_specifier" and node_text(child) == "static"
        for child in node.named_children
    )


def _macro_attributes(declaration: _FunctionDeclaration) -> tuple[Attribute, ...]:
    signature = declaration.signature
    if signature is not None:
        return (
            ("macro_wrapper", signature.wrapper),
            ("source_alias", signature.source_alias),
            ("expansion_alias", signature.name),
        )
    if declaration.wrapper is not None:
        wrapper, alias = declaration.wrapper
        return (
            ("macro_wrapper", wrapper),
            ("source_alias", alias),
            ("macro_signature_unresolved", True),
        )
    return ()


def _record_diagnostics(
    node: Node, path: str, graph: CodeGraph, unresolved: bool, recovered: bool
) -> None:
    if unresolved:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                "c",
                "c",
                make_location(node, path),
                "unsupported_syntax",
                "Declaration macro could not be expanded to one unambiguous function signature",
            )
        )
    if recovered:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                "c",
                "c",
                make_location(node, path),
                "syntax_recovery",
                "Recovered a balanced physical function body around unexpanded block macros; "
                "preprocessor control flow is not modeled",
            )
        )


def _call_edge(
    call_name: str,
    site: Node,
    func_id: str,
    module_id: str,
    path: str,
    *,
    recovered: bool,
    unknown_signature: bool,
) -> CodeEdge:
    indirect = "(" in call_name or "*" in call_name
    target = (
        f"{func_id}.$indirect.{call_name}"
        if indirect
        else _resolve_call_target(call_name, module_id)
    )
    broken = syntax_error_context(site)
    attributes = _call_attributes(indirect, recovered, unknown_signature, broken)
    if _indirect_site(call_name):
        attributes += (("indirect_call", True),)
    uncertain = indirect or recovered or broken
    return CodeEdge(
        source_id=func_id,
        target_id=target,
        kind=EdgeKind.CALLS,
        confidence=EdgeConfidence.UNCERTAIN if uncertain else _call_confidence(call_name),
        location=make_location(site, path),
        attributes=attributes,
    )


def _indirect_site(name: str) -> bool:
    return any(marker in name for marker in ("(", "*", ".", "->"))


def _call_attributes(
    indirect: bool, recovered: bool, unknown_signature: bool, broken: bool
) -> tuple[Attribute, ...]:
    flags = (
        ("binding_blocked", indirect),
        ("syntax_recovered", recovered),
        ("macro_signature_unresolved", unknown_signature),
        ("syntax_error_context", broken),
    )
    return tuple((name, True) for name, value in flags if value)


def _call_confidence(call_name: str) -> EdgeConfidence:
    """Determine confidence for a C call expression."""
    if "." in call_name or "->" in call_name:
        return EdgeConfidence.UNCERTAIN
    return EdgeConfidence.CERTAIN


def _resolve_call_target(
    call_name: str,
    module_id: str,
) -> str:
    """Resolve a call name to a target node ID."""
    if "." not in call_name and "->" not in call_name:
        return f"{module_id}:{call_name}"
    return call_name


def _get_function_name(node: Node) -> str:
    """Extract function name from a C function_definition.

    Handles nested declarator structures: the declarator may be
    a function_declarator, pointer_declarator, or nested
    combination thereof.
    """
    declarator = node.child_by_field_name("declarator")
    if declarator is None:
        return ""
    if declarator.type == "parenthesized_declarator":
        type_node = node.child_by_field_name("type")
        if type_node is not None:
            return node_text(type_node)
    return _dig_identifier(declarator)


def _dig_identifier(node: Node) -> str:
    """Recursively dig through declarator nodes to find the name."""
    if node.type == "identifier":
        return node_text(node)
    if node.type == "field_identifier":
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


def _extract_parameters(node: Node, macros: DeclarationMacros | None = None) -> list[Parameter]:
    """Extract parameters from a C function definition."""
    expanded = macros.parameter_declaration(node) if macros is not None else None
    node = expanded if expanded is not None else node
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
    """Find the defining function's parameters, before any returned function type."""
    result = None
    while node is not None:
        if node.type == "function_declarator":
            result = node
        declarator = node.child_by_field_name("declarator")
        if declarator is None:
            declarator = next(
                (
                    child
                    for child in node.named_children
                    if child.type.endswith("_declarator") or child.type == "identifier"
                ),
                None,
            )
        node = declarator
    return result


def fixed_parameter_count(node: Node, named_count: int) -> int | None:
    """Count C23 unnamed parameters without adding synthetic names to the graph."""
    declarator = _find_func_declarator(node.child_by_field_name("declarator"))
    params = declarator.child_by_field_name("parameters") if declarator else None
    if params is None or params.has_error:
        return None
    fields = [p for p in params.named_children if not p.is_extra]
    if any(p.type != "parameter_declaration" for p in fields):
        return None
    if len(fields) == 1:
        # A whole parameter-list macro looks like one type in unexpanded source.
        if named_count > 1:
            return named_count
        if fields[0].text == b"void":
            return 0
    return len(fields)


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
    """Extract return type from a C function definition."""
    declarator = node.child_by_field_name("declarator")
    if declarator is not None and declarator.type == "parenthesized_declarator":
        return None
    type_node = node.child_by_field_name("type")
    if type_node is None:
        return None
    text = node_text(type_node)
    if text:
        return TypeRef(name=text)
    return None


def _extract_docstring(node: Node) -> str | None:
    """Extract a doc comment preceding a function definition.

    Looks for /** ... */ or /// style comments immediately
    before the function node.
    """
    prev = node.prev_named_sibling
    if prev is None or prev.type != "comment":
        return None
    text = node_text(prev)
    if text.startswith("/**") or text.startswith("///"):
        return _clean_c_docstring(text)
    return None


def _clean_c_docstring(text: str) -> str:
    """Strip C doc-comment delimiters."""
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
