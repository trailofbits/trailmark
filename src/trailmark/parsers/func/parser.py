"""Func language parser using tree-sitter."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, TypeRef
from trailmark.parsers._binding_index import binding_scope, lexical_declaration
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
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import (
    collect_branches_and_calls,
    extract_parameters,
    first_child_type,
    named_children,
)
from trailmark.parsers.func._catches import parse_with_wildcard_catches, restore_headers

_EXTENSIONS = (".fc", ".func")
_BRANCH_TYPES = frozenset({"if_statement"})
_CALL_TYPES = frozenset({"function_application", "method_call"})


class FuncParser:
    """Parses Func source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "func"

    def __init__(self) -> None:
        self._parser = Parser(get_language("func"))

    @binding_scope
    def parse_file(self, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree, headers = parse_with_wildcard_catches(self._parser, source)
        graph = CodeGraph(
            language="func",
            root_path=file_path,
            source_digests={file_path: sha256(source).hexdigest()},
        )
        # FunC has no user-declared nominal types. Its atomic and polymorphic
        # type names cannot designate a type in a different source language.
        graph._parse_state.resolved_type_files.add(file_path)
        module_id = module_id_from_path(file_path)
        _visit_root(tree.root_node, file_path, module_id, graph)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        if headers:
            restore_headers(graph, headers)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        return parse_directory(
            self.parse_file, "func", dir_path, _EXTENSIONS, link_calls=_link_calls
        )


def _link_calls(graph: CodeGraph) -> None:
    """Prefer a specialized method, then the complete literal FunC identifier."""
    link_cross_file_calls(graph)
    functions: dict[str, list[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind == NodeKind.FUNCTION:
            functions.setdefault(unit.name, []).append(unit.id)
    for index, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS:
            continue
        attrs = dict(edge.attributes)
        variant = attrs.get("func_variant")
        candidates = functions.get(variant, []) if isinstance(variant, str) else []
        literal = attrs.get("func_qualified")
        if not candidates and isinstance(literal, str) and edge.target_id not in graph.nodes:
            candidates = functions.get(literal, [])
        if len(candidates) > 1 and edge.target_id not in candidates:
            # Competing specialized methods also rule out a bare fallback.
            graph.edges[index] = replace(
                edge,
                target_id=f"{edge.source_id}.$ambiguous{variant}" if variant else edge.target_id,
                confidence=EdgeConfidence.UNCERTAIN,
            )
        elif len(candidates) == 1 and candidates[0] != edge.target_id:
            graph.edges[index] = replace(
                edge, target_id=candidates[0], confidence=EdgeConfidence.INFERRED
            )


def _visit_root(root: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    add_module_node(root, file_path, module_id, graph)
    for child in named_children(root):
        if child.type == "include_directive":
            _extract_import(child, graph, module_id)
        elif child.type == "function_definition":
            _extract_function(child, file_path, module_id, graph)


def _extract_function(node: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    name_node = first_child_type(node, frozenset({"function_name"}))
    if name_node is None:
        return
    name = node_text(name_node)
    func_id = f"{module_id}:{name}"
    body = first_child_type(node, frozenset({"block_statement", "asm_function_body"}))
    branches, calls = collect_branches_and_calls(
        body,
        file_path,
        branch_types=_BRANCH_TYPES,
        call_types=_CALL_TYPES,
    )
    method_id = first_child_type(node, frozenset({"method_id"}))
    graph.nodes[func_id] = CodeUnit(
        id=func_id,
        name=name,
        kind=NodeKind.FUNCTION,
        location=make_location(node, file_path),
        parameters=extract_parameters(node),
        return_type=_return_type(node),
        cyclomatic_complexity=compute_complexity(branches),
        branches=tuple(branches),
        attributes=(("func_method_id", node_text(method_id)),) if method_id is not None else (),
    )
    add_contains_edge(graph, module_id, func_id)
    _add_calls(graph, calls, func_id, module_id, file_path, node)


def _add_calls(
    graph: CodeGraph,
    calls: list[tuple[str, Node]],
    func_id: str,
    module_id: str,
    file_path: str,
    declaration: Node,
) -> None:
    root = declaration.parent
    declared: set[str] = set()
    if root is not None:
        for child in root.named_children:
            name_node = child.child_by_field_name("name")
            if child.type == "function_definition" and name_node is not None:
                declared.add(node_text(name_node))
    for name, call in calls:
        attributes: tuple[tuple[str, str | bool], ...] = ()
        confidence = EdgeConfidence.CERTAIN
        # A double colon belongs to the identifier itself (e.g. op::item).
        # The shared call helper otherwise strips it as a namespace.
        function = call.child_by_field_name("function")
        if function is not None and function.type == "identifier":
            name = node_text(function)
        if call.type == "method_call":
            method = call.child_by_field_name("method_name")
            name = node_text(method) if method is not None else name
            prefix = "~" if node_text(call).lstrip().startswith("~") else "."
            variant = prefix + name
            attributes = (("func_variant", variant),)
            if variant in declared:
                name = variant
        elif (
            lexical_declaration(
                call,
                name,
                scopes=frozenset({"function_definition", "block_statement"}),
                declarations=(
                    ("parameter_declaration", "name"),
                    ("variable_declaration", "variable"),
                ),
            )
            is not None
        ):
            attributes = (("binding_blocked", True), ("binding_reason", "lexical_callable"))
            name = f"{func_id}.$binding.{name}"
            confidence = EdgeConfidence.UNCERTAIN
        target = f"{module_id}:{name}"
        if confidence == EdgeConfidence.UNCERTAIN:
            target = name
        elif "::" in name:
            attributes += (("func_qualified", name),)
        graph.edges.append(
            CodeEdge(
                source_id=func_id,
                target_id=target,
                kind=EdgeKind.CALLS,
                confidence=confidence,
                location=make_location(call, file_path),
                attributes=attributes,
            )
        )


def _return_type(node: Node) -> TypeRef | None:
    for child in named_children(node):
        if child.type in {"unit_type", "primitive_type", "function_type", "type_identifier"}:
            return TypeRef(name=node_text(child))
        if child.type == "function_name":
            return None
    return None


def _extract_import(node: Node, graph: CodeGraph, module_id: str) -> None:
    target = node_text(node).removeprefix("#include").strip().strip(";").strip('"<>')
    if target:
        graph.dependencies.append(target)
        graph.edges.append(CodeEdge(source_id=module_id, target_id=target, kind=EdgeKind.IMPORTS))
