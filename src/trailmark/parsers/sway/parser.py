"""Sway language parser using tree-sitter."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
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
from trailmark.parsers._simple import (
    add_call_edges,
    child_text,
    collect_branches_and_calls,
    extract_parameters,
    first_child_type,
    named_children,
    return_type_after_params,
)
from trailmark.parsers.sway._imports import LocalModules
from trailmark.parsers.sway._qualified import bind_inherent_calls

_EXTENSIONS = (".sw",)
_BRANCH_TYPES = frozenset({"if_expression", "match_expression", "match_branch", "while_expression"})
_CALL_TYPES = frozenset({"call_expression", "abi_call_expression"})


class SwayParser:
    """Parses Sway source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "sway"

    def __init__(self) -> None:
        self._parser = Parser(get_language("sway"))

    def parse_file(self, file_path: str) -> CodeGraph:
        return self._parse_file(None, file_path)

    def _parse_file(self, modules: LocalModules | None, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="sway", root_path=file_path)
        module_id = module_id_from_path(file_path)
        _visit_root(tree.root_node, file_path, module_id, graph)
        bind_inherent_calls(tree.root_node, graph, module_id, file_path)
        if modules is not None and not tree.root_node.has_error:
            modules.record(tree.root_node, module_id, file_path)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        modules = LocalModules()
        return parse_directory(
            partial(self._parse_file, modules),
            "sway",
            dir_path,
            _EXTENSIONS,
            link_calls=modules.link,
        )


def _visit_root(root: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    add_module_node(root, file_path, module_id, graph)
    children = named_children(root)
    # Implementations may precede their declarations. Install signatures first
    # so the concrete method always owns the body and the original method ID.
    interfaces: dict[str, str] = {}
    for child in children:
        if child.type in {"abi_item", "trait_item"}:
            if name := child.child_by_field_name("name"):
                interfaces[node_text(name)] = child.type
            if child.type == "abi_item":
                _extract_abi(child, file_path, module_id, graph)
    for child in children:
        if child.type in {"use_statement", "use_item", "use_declaration"}:
            _extract_import(child, graph, module_id, file_path)
        elif child.type == "struct_item":
            _extract_struct(child, file_path, module_id, module_id, graph)
        elif child.type == "impl_item":
            _extract_impl(child, file_path, module_id, graph, interfaces)
        elif child.type == "function_item":
            _extract_function(child, file_path, module_id, module_id, graph)


def _extract_abi(node: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    name = child_text(node, frozenset({"type_identifier", "identifier"}))
    if not name:
        return
    abi_id = f"{module_id}:{name}"
    graph.nodes[abi_id] = CodeUnit(
        id=abi_id,
        name=name,
        kind=NodeKind.INTERFACE,
        location=make_location(node, file_path),
        attributes=(("sway_abi", True),),
    )
    add_contains_edge(graph, module_id, abi_id)
    body = first_child_type(node, frozenset({"declaration_list"}))
    if body is None:
        return
    for child in named_children(body):
        if child.type == "function_signature_item":
            _extract_signature(child, file_path, module_id, abi_id, graph)


def _contract_interface(trait: Node, interfaces: dict[str, str]) -> tuple[str, bool]:
    """Resolve a local trait or ABI without borrowing the last segment of a module path."""
    base = trait.child_by_field_name("type") if trait.type == "generic_type" else trait
    if base and base.type == "scoped_type_identifier" and not base.child_by_field_name("path"):
        base = base.child_by_field_name("name")  # ::Name in the contract root
    if base and base.type == "type_identifier" and (name := node_text(base)) in interfaces:
        arguments = trait.child_by_field_name("type_arguments")
        return name + (node_text(arguments) if arguments else ""), interfaces[name] == "abi_item"
    # Preserve the existing heuristic for external interfaces of unknown origin.
    return node_text(trait), True


def _extract_impl(
    node: Node, file_path: str, module_id: str, graph: CodeGraph, interfaces: dict[str, str]
) -> None:
    owner = node.child_by_field_name("type")
    trait = node.child_by_field_name("trait")
    if owner is not None and owner.type == "generic_type":
        owner = owner.child_by_field_name("type")
    owner_name = node_text(owner) if owner is not None else ""
    abi = owner_name == "Contract"
    if abi and trait is not None:
        name, abi = _contract_interface(trait, interfaces)
    else:
        name = node_text(trait) if trait is not None else owner_name
    container_id = f"{module_id}:{name}" if name else module_id
    abi = abi or (
        container_id in graph.nodes
        and dict(graph.nodes[container_id].attributes).get("sway_abi") is True
    )
    if container_id != module_id and container_id not in graph.nodes:
        graph.nodes[container_id] = CodeUnit(
            id=container_id,
            name=name,
            kind=NodeKind.CONTRACT if owner_name == "Contract" else NodeKind.STRUCT,
            location=make_location(node, file_path),
        )
        add_contains_edge(graph, module_id, container_id)
    body = first_child_type(node, frozenset({"declaration_list"}))
    if body is None:
        return
    for child in named_children(body):
        if child.type == "function_item":
            _extract_function(child, file_path, module_id, container_id, graph, abi=abi)


def _extract_struct(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    name = child_text(node, frozenset({"type_identifier", "identifier"}))
    if not name:
        return
    struct_id = f"{module_id}:{name}"
    graph.nodes[struct_id] = CodeUnit(
        id=struct_id,
        name=name,
        kind=NodeKind.STRUCT,
        location=make_location(node, file_path),
    )
    add_contains_edge(graph, container_id, struct_id)


def _extract_signature(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    name = child_text(node, frozenset({"identifier"}))
    if not name:
        return
    method_id = f"{container_id}.{name}"
    graph.nodes[method_id] = CodeUnit(
        id=method_id,
        name=name,
        kind=NodeKind.METHOD,
        location=make_location(node, file_path),
        parameters=extract_parameters(node),
        return_type=return_type_after_params(node),
        attributes=(("sway_abi", True),),
    )
    add_contains_edge(graph, container_id, method_id)


def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
    *,
    abi: bool = False,
) -> None:
    name = child_text(node, frozenset({"identifier"}))
    if not name:
        return
    func_id = f"{container_id}.{name}" if container_id != module_id else f"{module_id}:{name}"
    previous = graph.nodes.get(func_id)
    if previous is not None and dict(previous.attributes).get("sway_abi"):
        declaration_id = f"{func_id}#declaration"
        graph.nodes[declaration_id] = replace(
            previous, id=declaration_id, attributes=(("declaration_only", True),)
        )
        add_contains_edge(graph, container_id, declaration_id)
    body = first_child_type(node, frozenset({"block"}))
    branches, calls = collect_branches_and_calls(
        body,
        file_path,
        branch_types=_BRANCH_TYPES,
        call_types=_CALL_TYPES,
    )
    public = any(
        c.type == "visibility_modifier" and node_text(c) == "pub" for c in node.named_children
    )
    graph.nodes[func_id] = CodeUnit(
        id=func_id,
        name=name,
        kind=NodeKind.METHOD if container_id != module_id else NodeKind.FUNCTION,
        location=make_location(node, file_path),
        parameters=extract_parameters(node),
        return_type=return_type_after_params(node),
        cyclomatic_complexity=compute_complexity(branches),
        branches=tuple(branches),
        attributes=(("sway_abi", abi),) + ((("sway_public", True),) if public else ()),
    )
    add_contains_edge(graph, container_id, func_id)
    for call in calls:
        call_container = container_id if node_text(call[1]).strip().startswith("self.") else None
        add_call_edges(graph, [call], func_id, module_id, file_path, call_container)


def _extract_import(node: Node, graph: CodeGraph, module_id: str, file_path: str) -> None:
    target = node_text(node.child_by_field_name("argument") or node).strip().strip(";")
    if target:
        graph.dependencies.append(target)
        graph.edges.append(
            CodeEdge(module_id, target, EdgeKind.IMPORTS, location=make_location(node, file_path))
        )
