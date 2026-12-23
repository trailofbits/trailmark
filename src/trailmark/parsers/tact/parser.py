"""Tact language parser using tree-sitter."""

from __future__ import annotations

from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind, Parameter, TypeRef
from trailmark.parsers._binding_index import binding_scope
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
    child_text,
    collect_branches_and_calls,
    first_child_type,
    named_children,
)
from trailmark.parsers.tact._calls import link_calls, receiver_attributes

_EXTENSIONS = (".tact",)
_BRANCH_TYPES = frozenset({"if_statement"})
_CALL_TYPES = frozenset({"method_call_expression", "static_call_expression"})
_FUNCTION_TYPES = frozenset(
    {
        "global_function",
        "storage_function",
        "native_function",
        "asm_function",
        "init_function",
        "receive_function",
        "bounced_function",
        "external_function",
    }
)


class TactParser:
    """Parses Tact source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "tact"

    def __init__(self) -> None:
        self._parser = Parser(get_language("tact"))

    def parse_file(self, file_path: str) -> CodeGraph:
        graph = self._parse(file_path)
        link_calls(graph)
        return graph

    @binding_scope
    def _parse(self, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="tact", root_path=file_path)
        module_id = module_id_from_path(file_path)
        _visit_root(tree.root_node, file_path, module_id, graph)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        return parse_directory(self._parse, "tact", dir_path, _EXTENSIONS, link_calls=link_calls)


def _visit_root(root: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    add_module_node(root, file_path, module_id, graph)
    for child in named_children(root):
        if child.type == "import":
            _extract_import(child, graph, module_id)
        elif child.type == "struct":
            _extract_struct(child, file_path, module_id, module_id, graph)
        elif child.type in {"contract", "trait"}:
            _extract_contract(child, file_path, module_id, graph)
        elif child.type in _FUNCTION_TYPES:
            _extract_function(child, file_path, module_id, module_id, graph)


def _extract_contract(node: Node, file_path: str, module_id: str, graph: CodeGraph) -> None:
    name = child_text(node, frozenset({"identifier"}))
    if not name:
        return
    contract_id = f"{module_id}:{name}"
    graph.nodes[contract_id] = CodeUnit(
        id=contract_id,
        name=name,
        kind=NodeKind.TRAIT if node.type == "trait" else NodeKind.CONTRACT,
        location=make_location(node, file_path),
    )
    add_contains_edge(graph, module_id, contract_id)
    traits = node.child_by_field_name("traits")
    if traits is not None:
        for trait in named_children(traits):
            if trait.type == "identifier":
                graph.edges.append(
                    CodeEdge(
                        contract_id,
                        f"{module_id}:{node_text(trait)}",
                        EdgeKind.INHERITS,
                        location=make_location(trait, file_path),
                    )
                )
    body = first_child_type(node, frozenset({"contract_body", "trait_body"}))
    if body is None:
        return
    for child in named_children(body):
        if child.type == "struct":
            _extract_struct(child, file_path, module_id, contract_id, graph)
        elif child.type in _FUNCTION_TYPES:
            _extract_function(child, file_path, module_id, contract_id, graph)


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


def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    base_name = _function_name(node)
    func_id, name = _unique_function_id(base_name, module_id, container_id, graph)
    body = first_child_type(node, frozenset({"function_body", "asm_function_body"}))
    branches, calls = collect_branches_and_calls(
        body,
        file_path,
        branch_types=_BRANCH_TYPES,
        call_types=_CALL_TYPES,
    )
    parameters = _parameters(node)
    attributes: list[Attribute] = [("tact_role", base_name)]
    if (native := node.child_by_field_name("func_name")) is not None:
        attributes.append(("tact_native_name", node_text(native)))
    if node.type == "storage_function" and body is None:
        attributes.append(("tact_abstract", True))
    modifiers = node.child_by_field_name("attributes")
    if modifiers is not None and any(c.type == "get_attribute" for c in modifiers.named_children):
        attributes.append(("tact_getter", True))
    extension = None
    if modifiers is not None and any(c.type == "extends" for c in modifiers.children):
        if (
            not node.has_error
            and parameters
            and parameters[0].name == "self"
            and parameters[0].type_ref is not None
        ):
            extension = parameters[0].type_ref.name
        attributes.append(("tact_extension", extension or ""))
    graph.nodes[func_id] = CodeUnit(
        id=func_id,
        name=name,
        kind=NodeKind.METHOD if container_id != module_id else NodeKind.FUNCTION,
        location=make_location(node, file_path),
        parameters=parameters,
        return_type=TypeRef(node_text(result))
        if (result := node.child_by_field_name("result")) is not None
        else None,
        cyclomatic_complexity=compute_complexity(branches),
        branches=tuple(branches),
        attributes=tuple(attributes),
    )
    add_contains_edge(graph, container_id, func_id)
    for _, site in calls:
        name_node = site.child_by_field_name("name")
        receiver = site.child_by_field_name("object")
        name = node_text(name_node) if name_node is not None else "<unknown>"
        if site.type == "static_call_expression":
            target = f"{module_id}:{name}"
            confidence = EdgeConfidence.CERTAIN
        elif receiver is not None and receiver.type == "self" and container_id != module_id:
            target = f"{container_id}.{name}"
            confidence = EdgeConfidence.CERTAIN
        else:
            target = f"{node_text(receiver) if receiver is not None else '?'}.{name}"
            confidence = EdgeConfidence.UNCERTAIN
        extra = receiver_attributes(site, receiver, extension, _FUNCTION_TYPES)
        if not extra:
            # An incomplete argument list cannot distinguish a global from a
            # same-named extension, even if the local declaration ID exists.
            target = f"{func_id}.<incomplete>.{name}"
            confidence = EdgeConfidence.UNCERTAIN
            extra = (("syntax_error_context", True),)
        graph.edges.append(
            CodeEdge(
                func_id,
                target,
                EdgeKind.CALLS,
                confidence=confidence,
                location=make_location(site, file_path),
                attributes=(("binding_blocked", confidence == EdgeConfidence.UNCERTAIN), *extra),
            )
        )


def _function_name(node: Node) -> str:
    if node.type == "init_function":
        return "init"
    if node.type == "receive_function":
        return "receive"
    if node.type == "bounced_function":
        return "bounced"
    if node.type == "external_function":
        return "external"
    name = node.child_by_field_name("name")
    return node_text(name) if name is not None else node.type


def _unique_function_id(
    base_name: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> tuple[str, str]:
    prefix = f"{container_id}." if container_id != module_id else f"{module_id}:"
    candidate = f"{prefix}{base_name}"
    if candidate not in graph.nodes:
        return candidate, base_name

    index = 2
    while True:
        name = f"{base_name}_{index}"
        candidate = f"{prefix}{name}"
        if candidate not in graph.nodes:
            return candidate, name
        index += 1


def _extract_import(node: Node, graph: CodeGraph, module_id: str) -> None:
    target = node_text(node).removeprefix("import").strip().strip(";").strip("\"'")
    if target:
        graph.dependencies.append(target)
        graph.edges.append(CodeEdge(source_id=module_id, target_id=target, kind=EdgeKind.IMPORTS))


def _parameters(node: Node) -> tuple[Parameter, ...]:
    singular = node.child_by_field_name("parameter")
    parameters = node.child_by_field_name("parameters")
    items = (
        [singular]
        if singular is not None
        else parameters.named_children
        if parameters is not None
        else []
    )
    result = []
    for item in items:
        if item.type != "parameter":
            continue
        name = item.child_by_field_name("name")
        annotation = item.child_by_field_name("type")
        if name is not None:
            result.append(
                Parameter(
                    node_text(name),
                    TypeRef(node_text(annotation)) if annotation is not None else None,
                )
            )
    return tuple(result)
