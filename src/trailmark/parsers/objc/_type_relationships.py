"""Resolve explicit Objective-C superclass and protocol names against visible declarations."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from tree_sitter import Node

from trailmark.models._parsing import ObjCTypeScope
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import (
    first_child_by_type,
    make_location,
    node_text,
    planned_root,
    planned_source,
)
from trailmark.parsers.c._macros import _include_guard


def protocol_name(name: str) -> str:
    return f"@protocol({name})"


def _protocols(node: Node) -> Iterator[Node]:
    if node.type == "protocol_declaration":
        protocols = first_child_by_type(node, "protocol_reference_list")
        if protocols is not None:
            yield from (child for child in protocols.named_children if child.type == "identifier")
    elif node.type == "class_interface":
        # The grammar uses parameterized_arguments for type parameters,
        # superclass arguments and protocols. Only the last group after
        # the superclass or category can be a protocol list.
        group = None
        for child in node.children:
            if child.type in {":", "("}:
                group = None
            elif child.type == "parameterized_arguments":
                group = child
        if group is None:
            return
        names = [n for n in group.named_children if n.type != "comment"]
        if all(
            n.type == "type_name"
            and len(n.named_children) == 1
            and n.named_children[0].type == "type_identifier"
            for n in names
        ):
            yield from names


def _declaration(node: Node, module: str, path: str, scope: ObjCTypeScope) -> None:
    name = first_child_by_type(node, "identifier")
    if name is None or node.has_error:
        return
    protocol = node.type == "protocol_declaration"
    key = protocol_name(node_text(name)) if protocol else node_text(name)
    if not first_child_by_type(node, "("):
        declarations = (
            scope.implementations if node.type == "class_implementation" else scope.declarations
        )
        position = (name.start_point.row + 1, name.start_point.column)
        declarations[key] = None if key in declarations else position
    owner = f"{module}:{key}"
    superclass = node.child_by_field_name("superclass")
    if superclass is not None:
        scope.bases.append(
            CodeEdge(
                owner,
                node_text(superclass),
                EdgeKind.INHERITS,
                EdgeConfidence.INFERRED,
                make_location(superclass, path),
            )
        )
    for adopted in _protocols(node):
        scope.bases.append(
            CodeEdge(
                owner,
                protocol_name(node_text(adopted)),
                EdgeKind.INHERITS if protocol else EdgeKind.IMPLEMENTS,
                EdgeConfidence.INFERRED,
                make_location(adopted, path),
            )
        )


def collect_bases(root: Node, module: str, graph: CodeGraph) -> None:
    """Collect direct declarations and selected local headers, retaining source order."""
    scope = ObjCTypeScope()
    graph._parse_state.objc_types[module] = scope
    first = next((node for node in root.named_children if node.type != "comment"), None)
    body = first if first and _include_guard(first) else root
    for node in body.named_children:
        if node.type in {"class_interface", "class_implementation", "protocol_declaration"}:
            _declaration(node, module, graph.root_path, scope)
        elif node.type == "protocol_forward_declaration":
            for name in node.named_children:
                if name.type == "identifier":
                    scope.forwards.setdefault(
                        protocol_name(node_text(name)),
                        (name.start_point.row + 1, name.start_point.column),
                    )
        elif node.type == "preproc_include":
            path = node.child_by_field_name("path")
            if path is None or path.type != "string_literal":
                continue
            raw = node_text(path)[1:-1]
            header = planned_source(str(Path(graph.root_path).parent / raw))
            if raw.endswith(".h") and header is not None and header[1] == "objc":
                scope.imports.setdefault(header[0], node.start_point.row + 1)
        elif node.type == "preproc_def" and (name := node.child_by_field_name("name")):
            scope.macros.setdefault(node_text(name), node.start_point.row + 1)
    if planned_root() is None:
        link_bases(graph)


def _headers(module: str, scopes: dict[str, ObjCTypeScope]) -> dict[str, int]:
    """Index each reachable header by its earliest inclusion, even through an umbrella."""
    found: dict[str, int] = {}
    for target, line in scopes[module].imports.items():
        pending = [target]
        while pending:
            key = pending.pop()
            if key != module and key in scopes and key not in found:
                found[key] = line
                pending.extend(scopes[key].imports)
    return found


def _target(
    name: str,
    position: tuple[int, int],
    visible: list[str],
    scopes: dict[str, ObjCTypeScope],
) -> str | None:
    module = visible[0]
    candidates = [key for key in visible if name in scopes[key].declarations]
    if not candidates:
        # Without an interface, Clang synthesizes one at the implementation.
        implicit = scopes[module].implementations.get(name)
        return f"{module}:{name}" if implicit and implicit < position else None
    if len(candidates) != 1:
        return None
    (source,) = candidates
    declaration = scopes[source].declarations[name]
    if declaration is None:
        return None
    # A forward protocol declaration introduces the name. A forward class
    # declaration alone cannot supply a superclass.
    if (
        source == module
        and declaration >= position
        and not any(
            name in scopes[key].forwards
            and (key != module or scopes[key].forwards[name] < position)
            for key in visible
        )
    ):
        return None
    return f"{source}:{name}"


def link_bases(graph: CodeGraph) -> None:
    """Use definitions visible where a base is written, never a directory-wide namesake."""
    scopes = graph._parse_state.objc_types
    linked: dict[tuple[str, str], CodeEdge] = {}
    for module, scope in scopes.items():
        if not scope.bases:
            continue
        headers = _headers(module, scopes)
        for edge in scope.bases:
            owner = graph.nodes.get(edge.source_id)
            if owner is None or edge.location is None:
                continue
            position = (edge.location.start_line, edge.location.start_col or 0)
            visible = [module, *(key for key, line in headers.items() if line < position[0])]
            declaration = _target(owner.id.partition(":")[2], position, visible, scopes)
            target = _target(edge.target_id, position, visible, scopes)
            if not declaration or not target or target == edge.source_id:
                continue
            base = graph.nodes.get(target)
            if base is None or declaration not in graph.nodes:
                continue
            if any(
                name in scopes[key].macros
                and (key != module or scopes[key].macros[name] < position[0])
                for key in visible
                for name in (owner.name, base.name)
            ):
                continue
            if owner.kind == NodeKind.CLASS and edge.kind == EdgeKind.INHERITS:
                if base.kind != NodeKind.CLASS or owner.name == base.name:
                    continue
                # An implementation cannot override its interface's superclass.
                if any(
                    dict(unit.attributes).get("objc_superclass") != base.name
                    for unit in (owner, graph.nodes[declaration])
                ):
                    continue
            elif base.kind != NodeKind.INTERFACE:
                continue
            linked.setdefault(
                (edge.source_id, target),
                replace(edge, target_id=target, attributes=(("exact_target", True),)),
            )
    graph.edges.extend(linked.values())
