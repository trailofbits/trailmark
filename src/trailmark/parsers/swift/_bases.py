"""Swift nominal headers. A colon alone does not distinguish class and protocol."""

from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node

from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._nominal import NominalBases, type_parameters


def _headers(root: Node) -> Iterator[tuple[Node, str, bool]]:
    for node in root.named_children:
        if node.type not in {"class_declaration", "protocol_declaration", "typealias_declaration"}:
            continue
        name = node.child_by_field_name("name")
        if name is None or name.type != "type_identifier" or first_child_by_type(node, "actor"):
            continue
        modifiers = first_child_by_type(node, "modifiers")
        visibility = first_child_by_type(modifiers, "visibility_modifier") if modifiers else None
        yield (
            node,
            node_text(name),
            not visibility or node_text(visibility) not in {"fileprivate", "private"},
        )


def _extensions(root: Node, local: dict[str, CodeUnit]) -> Iterator[tuple[Node, CodeUnit]]:
    """Only unconditional extensions of a unique type declared in this file."""
    for node in root.named_children:
        if (
            node.type != "class_declaration"
            or not first_child_by_type(node, "extension")
            or first_child_by_type(node, "type_constraints")
            or node.has_error
        ):
            continue
        name = node.child_by_field_name("name")
        if name is None or name.type != "user_type" or len(name.named_children) != 1:
            continue
        owner = local.get(node_text(name))
        if owner is not None and owner.kind != NodeKind.INTERFACE:
            yield node, owner


def collect_bases(bases: NominalBases, graph: CodeGraph, module_id: str, root: Node) -> None:
    if first_child_by_type(root, "directive"):
        return
    directory = str(Path(graph.root_path).parent)
    # Directory proximity approximates one module only in the absence of imports.
    imports = [node for node in root.named_children if node.type == "import_declaration"]
    scopes = () if imports else (directory,)
    imported = {
        node_text(path).rsplit(".", 1)[1]
        for node in imports
        if (path := first_child_by_type(node, "identifier")) and "." in node_text(path)
    }
    declarations = list(bases.declarations(graph, module_id, directory, _headers(root)))
    local = {owner.name: owner for _, owner in declarations if owner.name not in imported}
    parameters = {owner.id: type_parameters(node) for node, owner in declarations}
    for node, owner in [*declarations, *_extensions(root, local)]:
        extension = first_child_by_type(node, "extension")
        shadowed = imported | parameters[owner.id]
        for clause in node.named_children:
            if clause.type != "inheritance_specifier" or clause.has_error:
                continue
            base = clause.child_by_field_name("inherits_from")
            if base is None or base.type != "user_type":
                continue
            names = [node_text(c) for c in base.named_children if c.type == "type_identifier"]
            if len(names) == 1 and names[0] not in shadowed:
                bases.add(
                    owner,
                    names[0],
                    make_location(base, graph.root_path),
                    scopes,
                    kind=EdgeKind.IMPLEMENTS if extension else None,
                )
