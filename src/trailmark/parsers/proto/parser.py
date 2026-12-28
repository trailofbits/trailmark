"""Protocol Buffers parser using tree-sitter."""

from __future__ import annotations

from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark._source_context import source_path_key
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, Parameter, TypeRef
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import child_text, first_child_type, named_children
from trailmark.parsers.proto._resolution import Schema, TypeUse, link_types

_EXTENSIONS = (".proto",)


class ProtoParser:
    """Parses Protocol Buffers schemas into CodeGraph."""

    @property
    def language(self) -> str:
        return "proto"

    def __init__(self) -> None:
        self._parser = Parser(get_language("proto"))

    def parse_file(self, file_path: str) -> CodeGraph:
        graph, schema = self._parse_file(file_path)
        link_types(graph, {Path(file_path).name: schema})
        return graph

    def _parse_file(self, file_path: str) -> tuple[CodeGraph, Schema]:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="proto", root_path=file_path)
        package = _package_id(tree.root_node)
        module_id = package or module_id_from_path(file_path)
        schema = Schema(package, graph.dependencies)
        _visit_root(tree.root_node, file_path, module_id, graph, schema)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        # The generic index cannot distinguish packages from file IDs or enforce imports.
        graph._parse_state.resolved_type_files.add(file_path)
        return graph, schema

    def parse_directory(self, dir_path: str) -> CodeGraph:
        schemas: dict[str, Schema] = {}

        def parse_schema(file_path: str) -> CodeGraph:
            graph, schema = self._parse_file(file_path)
            schemas[source_path_key(file_path, dir_path)[1]] = schema
            return graph

        return parse_directory(
            parse_schema,
            "proto",
            dir_path,
            _EXTENSIONS,
            link_calls=lambda graph: link_types(graph, schemas),
        )


def _visit_root(
    root: Node, file_path: str, module_id: str, graph: CodeGraph, schema: Schema
) -> None:
    add_module_node(root, file_path, module_id, graph)
    for child in named_children(root):
        if child.type == "import":
            target = _extract_import(child, graph, module_id)
            if target and any(token.type == "public" for token in child.children):
                schema.public_imports.append(target)
        elif child.type == "service":
            _extract_service(child, file_path, module_id, graph, schema)
        elif child.type == "message":
            _extract_message(child, file_path, module_id, module_id, graph, schema)
        elif child.type == "enum":
            _extract_enum(child, file_path, module_id, module_id, graph, schema)


def _qualified_name(node: Node) -> str:
    """Ignore trivia between name components while retaining the leading dot."""
    return "".join(node_text(child) for child in node.children if child.type in {"identifier", "."})


def _package_id(root: Node) -> str:
    for child in named_children(root):
        if child.type == "package":
            name = first_child_type(child, {"full_ident"})
            return _qualified_name(name) if name is not None else ""
    return ""


def _extract_service(
    node: Node, file_path: str, module_id: str, graph: CodeGraph, schema: Schema
) -> None:
    name = child_text(node, frozenset({"service_name"}))
    if not name:
        return
    service_id = f"{module_id}:{name}"
    graph.nodes[service_id] = CodeUnit(
        id=service_id,
        name=name,
        kind=NodeKind.INTERFACE,
        location=make_location(node, file_path),
    )
    add_contains_edge(graph, module_id, service_id)
    for child in named_children(node):
        if child.type == "rpc":
            _extract_rpc(child, file_path, service_id, graph, schema)


def _extract_rpc(
    node: Node, file_path: str, service_id: str, graph: CodeGraph, schema: Schema
) -> None:
    name = child_text(node, frozenset({"rpc_name"}))
    types = [child for child in named_children(node) if child.type == "message_or_enum_type"]
    params = (
        (Parameter(name="request", type_ref=TypeRef(name=node_text(types[0]))),) if types else ()
    )
    return_type = TypeRef(name=node_text(types[1])) if len(types) > 1 else None
    rpc_id = f"{service_id}.{name}"
    graph.nodes[rpc_id] = CodeUnit(
        id=rpc_id,
        name=name,
        kind=NodeKind.METHOD,
        location=make_location(node, file_path),
        parameters=params,
        return_type=return_type,
        attributes=(("schema_role", "rpc"),),
    )
    add_contains_edge(graph, service_id, rpc_id)
    for ref in types:
        schema.uses.append(TypeUse(graph.nodes[rpc_id], _qualified_name(ref), node_text(ref)))


def _extract_message(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
    schema: Schema,
) -> None:
    name = child_text(node, frozenset({"message_name"}))
    if not name:
        return
    message_id = f"{module_id}:{name}" if container_id == module_id else f"{container_id}.{name}"
    graph.nodes[message_id] = CodeUnit(
        id=message_id,
        name=name,
        kind=NodeKind.STRUCT,
        location=make_location(node, file_path),
    )
    add_contains_edge(graph, container_id, message_id)
    schema.declarations.append(graph.nodes[message_id])
    body = first_child_type(node, frozenset({"message_body"}))
    if body is None:
        return
    for child in named_children(body):
        if child.type in {"field", "map_field"}:
            _extract_field(child, file_path, message_id, graph, schema)
        elif child.type == "oneof":
            group = child_text(child, frozenset({"identifier"}))
            for member in named_children(child):
                if member.type == "oneof_field":
                    _extract_field(member, file_path, message_id, graph, schema, oneof=group)
        elif child.type == "message":
            _extract_message(child, file_path, module_id, message_id, graph, schema)
        elif child.type == "enum":
            _extract_enum(child, file_path, module_id, message_id, graph, schema)


def _extract_field(
    node: Node,
    file_path: str,
    message_id: str,
    graph: CodeGraph,
    schema: Schema,
    *,
    oneof: str = "",
) -> None:
    name = child_text(node, frozenset({"identifier"}))
    type_node = first_child_type(node, frozenset({"type", "message_or_enum_type"}))
    field_id = f"{message_id}.{name}"
    type_ref = TypeRef(name=node_text(type_node)) if type_node else None
    if node.type == "map_field" and type_ref is not None:
        key = child_text(node, frozenset({"key_type"}))
        type_ref = TypeRef(name="map", generic_args=(TypeRef(name=key), type_ref))
    graph.nodes[field_id] = CodeUnit(
        id=field_id,
        name=name,
        kind=NodeKind.METHOD,
        location=make_location(node, file_path),
        return_type=type_ref,
        attributes=(("schema_role", "field"),) + ((("oneof", oneof),) if oneof else ()),
    )
    add_contains_edge(graph, message_id, field_id)
    if type_node is not None:
        ref = (
            first_child_type(type_node, {"message_or_enum_type"})
            if type_node.type == "type"
            else type_node
        )
        if ref is not None:
            schema.uses.append(TypeUse(graph.nodes[field_id], _qualified_name(ref), node_text(ref)))


def _extract_enum(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
    schema: Schema,
) -> None:
    name = child_text(node, frozenset({"enum_name", "identifier"}))
    if not name:
        return
    enum_id = f"{module_id}:{name}" if container_id == module_id else f"{container_id}.{name}"
    graph.nodes[enum_id] = CodeUnit(
        id=enum_id,
        name=name,
        kind=NodeKind.ENUM,
        location=make_location(node, file_path),
    )
    add_contains_edge(graph, container_id, enum_id)
    schema.declarations.append(graph.nodes[enum_id])


def _extract_import(node: Node, graph: CodeGraph, module_id: str) -> str:
    path = node.child_by_field_name("path")
    target = node_text(path).strip("\"'") if path is not None else ""
    if target:
        graph.dependencies.append(target)
        graph.edges.append(CodeEdge(source_id=module_id, target_id=target, kind=EdgeKind.IMPORTS))
    return target
