"""Cairo language parser using tree-sitter."""

from __future__ import annotations

import re
from dataclasses import replace
from functools import partial
from pathlib import Path

from tree_sitter import Language, Node, Parser

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    TypeRef,
)
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    collect_body_info,
    compute_complexity,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers.cairo._qualified import CrateCalls, resolve_qualified_calls
from trailmark.parsers.cairo._self_calls import (
    bind_self_calls,
    impl_parameters,
    self_call,
    self_parameter,
)
from trailmark.tree_sitter_custom._native import bundled_language

_BRANCH_NODE_TYPES = frozenset(
    {
        "if_expression",
        "match_arm",
        "else_clause",
    }
)

_THROW_TYPES: frozenset[str] = frozenset()

_EXTENSIONS = (".cairo",)


_COMPONENT_DECLARATION = re.compile(
    rb"(?m)^[ \t]*(component!\([ \t\w:,]+\)|impl[ \t]+\w+[ \t]*=[ \t]*\w[\w:<> ,]*);"
)


def _attribute_start(root: Node, source: bytes, start: int) -> int | None:
    """Include attached attributes so the next declaration cannot inherit them."""
    while start:
        while start and source[start - 1] in b" \t\r\n":
            start -= 1
        if not start:
            break
        token = root.descendant_for_byte_range(start - 1, start)
        if token is None or token.end_byte != start:
            return None
        if token.type == "comment":
            start = token.start_byte
        elif token.type in {";", "{", "}"}:
            break
        elif token.type == "]" and source.endswith(b"#[abi(embed_v0)]", 0, start):
            # A rejected alias may also have hidden the attribute node.
            start -= len(b"#[abi(embed_v0)]")
        elif token.type == "]" and token.parent and token.parent.type == "attribute_item":
            start = token.parent.start_byte
        else:
            return None
    return start


def declaration_root(parser: Parser, source: bytes, root: Node) -> Node:
    """Recover sibling functions obscured by component macros and impl aliases."""
    if not root.has_error or b"component!" not in source:
        return root
    masked = bytearray(source)
    for match in _COMPONENT_DECLARATION.finditer(source):
        start = match.start(1)
        token = root.descendant_for_byte_range(start, start + 1)
        if (
            token is not None
            and token.start_byte == start
            and token.text in {b"component", b"impl"}
        ):
            begin = _attribute_start(root, source, start)
            if begin is None:
                return root
            masked[begin : match.end()] = re.sub(rb"[^\r\n]", b" ", source[begin : match.end()])
    if masked == source:
        return root
    retry = parser.parse(bytes(masked)).root_node
    return retry if _declarations_intact(retry) else root


def _declarations_intact(root: Node) -> bool:
    """Allow unsupported expressions only inside delimited function bodies."""
    pending = [root]
    while pending:
        node = pending.pop()
        if not node.has_error:
            continue
        if node.is_error or node.is_missing:
            return False
        if node.type == "block" and node.parent and node.parent.type == "function_definition":
            if (
                node.child_count < 2
                or node.child(0).text != b"{"
                or node.child(node.child_count - 1).text != b"}"
            ):
                return False
            continue
        pending.extend(child for child in node.children if child.has_error)
    return True


class CairoParser:
    """Parses Cairo source files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "cairo"

    def __init__(self) -> None:
        self._parser = Parser(Language(bundled_language("cairo")))

    def parse_file(self, file_path: str) -> CodeGraph:
        """Parse a single Cairo file into a CodeGraph."""
        return self._parse_file(file_path, crate=None)

    def _parse_file(self, file_path: str, *, crate: CrateCalls | None) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="cairo", root_path=file_path)
        module_id = module_id_from_path(file_path)
        add_module_node(tree.root_node, file_path, module_id, graph)
        root = declaration_root(self._parser, source, tree.root_node)
        _visit_module(root, file_path, module_id, graph, crate)
        resolve_qualified_calls(root, graph, module_id, crate)
        _resolve_lexical_calls(graph)
        bind_self_calls(graph)
        collect_source_evidence(root, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        """Parse all .cairo files under dir_path into a merged graph."""
        crate = CrateCalls()
        return parse_directory(
            partial(self._parse_file, crate=crate),
            "cairo",
            dir_path,
            _EXTENSIONS,
            link_calls=crate.link,
        )


def _visit_module(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    crate: CrateCalls | None = None,
) -> None:
    """Walk the top-level of a Cairo file, extracting nodes and edges."""
    # Cairo root is program > cairo_1_file; navigate one level deeper.
    file_node = _find_cairo_file_node(root)
    if file_node is None:
        return
    if crate:
        crate.register(file_node, graph, module_id)
    for child in file_node.children:
        _visit_top_level(child, file_path, module_id, graph)


def _find_cairo_file_node(root: Node) -> Node | None:
    """Find the cairo_1_file node inside the root program node."""
    for child in root.children:
        if child.type == "cairo_1_file":
            return child
    return root if root.type == "cairo_1_file" else None


def _visit_top_level(
    child: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Dispatch a single top-level node."""
    if child.type == "function_definition":
        _extract_function(child, file_path, module_id, None, graph)
    elif child.type == "trait_item":
        _extract_trait(child, file_path, module_id, graph)
    elif child.type == "struct_item":
        _extract_struct(child, file_path, module_id, graph)
    elif child.type == "enum_item":
        _extract_enum(child, file_path, module_id, graph)
    elif child.type == "mod_item":
        _extract_mod(child, file_path, module_id, graph)
    elif child.type == "impl_item":
        _extract_impl(child, file_path, module_id, graph)
    elif child.type == "use_declaration":
        _extract_import(child, graph)


def _extract_mod(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    owner_id: str | None = None,
) -> None:
    """Extract a mod item, using CONTRACT kind for starknet contracts."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    mod_name = node_text(name_node)
    parent_id = owner_id or module_id
    mod_id = _child_id(parent_id, mod_name, module_id)
    kind = NodeKind.CONTRACT if _has_contract_attr(node) else NodeKind.MODULE
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=mod_id,
        name=mod_name,
        kind=kind,
        location=make_location(node, file_path),
        docstring=docstring,
    )
    graph.nodes[mod_id] = unit
    add_contains_edge(graph, parent_id, mod_id)

    body = node.child_by_field_name("body")
    if body is None:
        return
    for child in body.children:
        _visit_mod_body_child(child, file_path, module_id, mod_id, graph)


def _visit_mod_body_child(
    child: Node,
    file_path: str,
    module_id: str,
    mod_id: str,
    graph: CodeGraph,
) -> None:
    """Dispatch a child inside a mod body."""
    if child.type == "function_definition":
        _extract_function(child, file_path, module_id, mod_id, graph)
    elif child.type == "struct_item":
        _extract_struct_in(child, file_path, module_id, mod_id, graph)
    elif child.type == "enum_item":
        _extract_enum_in(child, file_path, module_id, mod_id, graph)
    elif child.type == "impl_item":
        _extract_impl_in(child, file_path, module_id, mod_id, graph)
    elif child.type == "trait_item":
        _extract_trait(child, file_path, module_id, graph, owner_id=mod_id)
    elif child.type == "mod_item":
        _extract_mod(child, file_path, module_id, graph, owner_id=mod_id)
    elif child.type == "use_declaration":
        _extract_import(child, graph)


def _has_contract_attr(node: Node) -> bool:
    """Check if preceding attribute_item siblings contain starknet::contract."""
    prev = node.prev_named_sibling
    while prev is not None and prev.type == "attribute_item":
        if "starknet::contract" in node_text(prev):
            return True
        prev = prev.prev_named_sibling
    return False


def _extract_trait(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    owner_id: str | None = None,
) -> None:
    """Extract a trait definition and its method signatures."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    trait_name = node_text(name_node)
    trait_id = _child_id(owner_id or module_id, trait_name, module_id)
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=trait_id,
        name=trait_name,
        kind=NodeKind.TRAIT,
        location=make_location(node, file_path),
        docstring=docstring,
    )
    graph.nodes[trait_id] = unit
    add_contains_edge(graph, owner_id or module_id, trait_id)

    body = node.child_by_field_name("body")
    if body is None:
        return
    for child in body.children:
        if child.type in ("function_definition", "function_signature"):
            _extract_function(child, file_path, module_id, trait_id, graph)


def _extract_struct(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a top-level struct definition."""
    _extract_struct_impl(node, file_path, module_id, module_id, graph)


def _extract_struct_in(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a struct inside a mod/contract."""
    _extract_struct_impl(node, file_path, module_id, container_id, graph)


def _extract_struct_impl(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a struct definition into the graph."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    struct_name = node_text(name_node)
    struct_id = _child_id(container_id, struct_name, module_id)
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=struct_id,
        name=struct_name,
        kind=NodeKind.STRUCT,
        location=make_location(node, file_path),
        docstring=docstring,
    )
    graph.nodes[struct_id] = unit
    add_contains_edge(graph, container_id, struct_id)


def _extract_enum(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a top-level enum definition."""
    _extract_enum_impl(node, file_path, module_id, module_id, graph)


def _extract_enum_in(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    """Extract an enum inside a mod/contract."""
    _extract_enum_impl(node, file_path, module_id, container_id, graph)


def _extract_enum_impl(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str,
    graph: CodeGraph,
) -> None:
    """Extract an enum definition into the graph."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    enum_name = node_text(name_node)
    enum_id = _child_id(container_id, enum_name, module_id)
    docstring = _extract_docstring(node)

    unit = CodeUnit(
        id=enum_id,
        name=enum_name,
        kind=NodeKind.ENUM,
        location=make_location(node, file_path),
        docstring=docstring,
    )
    graph.nodes[enum_id] = unit
    add_contains_edge(graph, container_id, enum_id)


def _extract_impl(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Extract a top-level impl block."""
    _extract_impl_core(node, file_path, module_id, None, graph)


def _extract_impl_in(
    node: Node,
    file_path: str,
    module_id: str,
    mod_id: str,
    graph: CodeGraph,
) -> None:
    """Extract an impl block inside a mod/contract."""
    _extract_impl_core(node, file_path, module_id, mod_id, graph)


def _extract_impl_core(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str | None,
    graph: CodeGraph,
) -> None:
    """Extract an impl block, resolving the type it implements for."""
    impl_name = _get_impl_name(node)
    if not impl_name:
        return
    owner_id = container_id or module_id
    type_id = _child_id(owner_id, impl_name, module_id)
    prior = graph.nodes.get(type_id)
    count = dict(prior.attributes).get("cairo_impl_count") if prior else None
    graph.nodes[type_id] = CodeUnit(
        id=type_id,
        name=impl_name,
        kind=NodeKind.NAMESPACE,
        location=make_location(node, file_path),
        attributes=(
            ("cairo_impl", True),
            ("cairo_impl_parameters", impl_parameters(node)),
            ("cairo_impl_count", count + 1 if isinstance(count, int) else 1),
        ),
    )
    add_contains_edge(graph, owner_id, type_id)

    _add_implements_edge(node, type_id, module_id, graph)
    exposed = False
    previous = node.prev_named_sibling
    while previous is not None and previous.type == "attribute_item":
        if "abi(embed_v0)" in "".join(node_text(previous).split()):
            exposed = (
                container_id is not None and graph.nodes[container_id].kind == NodeKind.CONTRACT
            )
        previous = previous.prev_named_sibling

    body = _find_child_by_type(node, "block")
    if body is None:
        return
    for child in body.children:
        if child.type == "function_definition":
            _extract_function(child, file_path, module_id, type_id, graph)
            if exposed:
                method_id = f"{type_id}.{_get_function_name(child)}"
                method = graph.nodes.get(method_id)
                if method is not None:
                    graph.nodes[method_id] = replace(
                        method, attributes=(*method.attributes, ("cairo_abi", True))
                    )


def _get_impl_name(node: Node) -> str:
    """Extract the impl name (first type_identifier child)."""
    for child in node.children:
        if child.type == "type_identifier":
            return node_text(child)
    return ""


def _add_implements_edge(
    node: Node,
    type_id: str,
    module_id: str,
    graph: CodeGraph,
) -> None:
    """Add an IMPLEMENTS edge if the impl has a trait reference."""
    found_of = False
    for child in node.children:
        if child.type == "of":
            found_of = True
        elif found_of and child.type == "generic_type":
            trait_type = child.child_by_field_name("type")
            if trait_type is not None:
                trait_name = node_text(trait_type)
                trait_id = f"{module_id}:{trait_name}"
                graph.edges.append(
                    CodeEdge(
                        source_id=type_id,
                        target_id=trait_id,
                        kind=EdgeKind.IMPLEMENTS,
                        confidence=EdgeConfidence.CERTAIN,
                    )
                )
            return


def _extract_function(
    node: Node,
    file_path: str,
    module_id: str,
    container_id: str | None,
    graph: CodeGraph,
) -> None:
    """Extract a function or method definition."""
    func_name = _get_function_name(node)
    if not func_name:
        return

    if container_id is not None:
        func_id = f"{container_id}.{func_name}"
        kind = NodeKind.METHOD
        owner = container_id
    else:
        func_id = f"{module_id}:{func_name}"
        kind = NodeKind.FUNCTION
        owner = module_id

    params = _extract_parameters(node)
    return_type = _extract_return_type(node)
    body = _find_child_by_type(node, "block")

    branches, exception_types, calls = _collect_func_body(body, file_path)
    complexity = compute_complexity(branches)
    docstring = _extract_docstring(node)
    prior = graph.nodes.get(func_id)
    count = dict(prior.attributes).get("cairo_definition_count") if prior else None
    unit = CodeUnit(
        id=func_id,
        name=func_name,
        kind=kind,
        location=make_location(node, file_path),
        parameters=tuple(params),
        return_type=return_type,
        exception_types=tuple(exception_types),
        cyclomatic_complexity=complexity,
        branches=tuple(branches),
        docstring=docstring,
        attributes=(
            *self_parameter(node),
            ("cairo_definition_count", count + 1 if isinstance(count, int) else 1),
        ),
    )
    graph.nodes[func_id] = unit
    add_contains_edge(graph, owner, func_id)

    _add_call_edges(calls, func_id, module_id, container_id, file_path, graph)


def _get_function_name(node: Node) -> str:
    """Extract the function name (first identifier child)."""
    for child in node.children:
        if child.type == "identifier":
            return node_text(child)
    return ""


def _collect_func_body(
    body: Node | None,
    file_path: str,
) -> tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]]:
    """Collect branches, exceptions, and calls from a function body."""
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
        )
    return branches, exception_types, calls


def _extract_parameters(node: Node) -> list[Parameter]:
    """Extract parameters from a function definition, skipping self."""
    params: list[Parameter] = []
    for child in node.children:
        if child.type == "parameter":
            _extract_single_param(child, params)
    return params


def _extract_single_param(
    param: Node,
    params: list[Parameter],
) -> None:
    """Extract name and type from a Cairo parameter node."""
    name_node = None
    type_node = None
    for child in param.children:
        if child.type == "identifier":
            name_node = child
        elif child.type == "self":
            return
        elif child.type in (
            "primitive_type",
            "type_identifier",
            "generic_type",
            "reference_type",
            "at_type",
            "scoped_type_identifier",
        ):
            type_node = child
    if name_node is None:
        return
    name = node_text(name_node)
    type_ref = TypeRef(name=node_text(type_node)) if type_node else None
    params.append(Parameter(name=name, type_ref=type_ref))


def _extract_return_type(node: Node) -> TypeRef | None:
    """Extract the return type from a Cairo function definition."""
    returns = node.child_by_field_name("returns")
    if returns is None:
        return None
    return TypeRef(name=node_text(returns))


def _extract_docstring(node: Node) -> str | None:
    """Extract /// doc comments preceding a node.

    Skips attribute_item siblings between comments and the node.
    Cairo uses "comment" node type (not "line_comment").
    """
    lines: list[str] = []
    prev = node.prev_named_sibling
    # Skip over attribute items to reach doc comments.
    while prev is not None and prev.type == "attribute_item":
        prev = prev.prev_named_sibling
    while prev is not None and prev.type == "comment":
        text = node_text(prev)
        if text.startswith("///"):
            lines.append(text[3:].strip())
            prev = prev.prev_named_sibling
        else:
            break
    if not lines:
        return None
    lines.reverse()
    return "\n".join(lines)


def _add_call_edges(
    calls: list[tuple[str, Node]],
    source_id: str,
    module_id: str,
    container_id: str | None,
    file_path: str,
    graph: CodeGraph,
) -> None:
    """Add CALLS edges for all collected call expressions."""
    for call_name, call_node in calls:
        target_id = _resolve_call_target(call_name, module_id, container_id)
        confidence = _call_confidence(call_name)
        graph.edges.append(
            self_call(
                CodeEdge(
                    source_id=source_id,
                    target_id=target_id,
                    kind=EdgeKind.CALLS,
                    confidence=confidence,
                    location=make_location(call_node, file_path),
                ),
                call_node,
                graph,
            )
        )


def _call_confidence(call_name: str) -> EdgeConfidence:
    """Determine confidence for a Cairo call expression."""
    if "." in call_name or "::" in call_name:
        return EdgeConfidence.INFERRED
    return EdgeConfidence.CERTAIN


def _resolve_call_target(
    call_name: str,
    module_id: str,
    container_id: str | None,
) -> str:
    """Resolve a call name to a target node ID."""
    if "." not in call_name and "::" not in call_name:
        return f"{module_id}:{call_name}"
    return call_name


def _extract_import(node: Node, graph: CodeGraph) -> None:
    """Extract use declarations as dependency info."""
    for child in node.children:
        if child.type in ("scoped_identifier", "identifier"):
            dep = _first_path_segment(child)
            if dep and dep not in graph.dependencies:
                graph.dependencies.append(dep)
            return


def _first_path_segment(node: Node) -> str:
    """Extract the first path segment from a use path."""
    if node.type == "identifier":
        return node_text(node)
    for child in node.children:
        if child.type == "identifier":
            return node_text(child)
        if child.type == "scoped_identifier":
            return _first_path_segment(child)
    return ""


def _find_child_by_type(node: Node, type_name: str) -> Node | None:
    """Find the first child with the given type."""
    for child in node.children:
        if child.type == type_name:
            return child
    return None


def _child_id(owner: str, name: str, module: str) -> str:
    return f"{owner}:{name}" if owner == module else f"{owner}.{name}"


def _resolve_lexical_calls(graph: CodeGraph) -> None:
    owners = {
        edge.target_id: edge.source_id for edge in graph.edges if edge.kind == EdgeKind.CONTAINS
    }
    edges = []
    for edge in graph.edges:
        module, _, raw = edge.target_id.partition(":")
        if (
            edge.kind == EdgeKind.CALLS
            and module == edge.source_id.partition(":")[0]
            and raw
            and "." not in raw
        ):
            source = graph.nodes[edge.source_id]
            if any(parameter.name == raw for parameter in source.parameters):
                edge = replace(
                    edge,
                    target_id=f"{edge.source_id}.$binding.{raw}",
                    confidence=EdgeConfidence.UNCERTAIN,
                    attributes=(("binding_blocked", True),),
                )
            else:
                owner = owners.get(edge.source_id)
                while owner in graph.nodes:
                    unit = graph.nodes[owner]
                    candidate = f"{owner}.{raw}"
                    if (
                        unit.kind in {NodeKind.MODULE, NodeKind.CONTRACT}
                        and candidate in graph.nodes
                    ):
                        edge = replace(edge, target_id=candidate)
                        break
                    owner = owners.get(owner)
        edges.append(edge)
    graph.edges[:] = edges
