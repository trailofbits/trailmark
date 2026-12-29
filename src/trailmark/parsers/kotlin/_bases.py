"""Kotlin direct superclasses, superinterfaces and delegated interfaces."""

from collections.abc import Iterator

from tree_sitter import Node

from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._jvm import explicit_imports
from trailmark.parsers._nominal import NominalBases, type_parameters


def _headers(root: Node) -> Iterator[tuple[Node, str, bool]]:
    for node in root.named_children:
        if node.type not in {"class_declaration", "object_declaration", "type_alias"}:
            continue
        name = first_child_by_type(node, "type_identifier")
        if name is None:
            continue
        modifiers = first_child_by_type(node, "modifiers")
        visibility = first_child_by_type(modifiers, "visibility_modifier") if modifiers else None
        yield node, node_text(name), not visibility or node_text(visibility) != "private"


def collect_bases(
    bases: NominalBases, graph: CodeGraph, module_id: str, root: Node, package: str
) -> None:
    wildcards: set[str] = set()
    imports = explicit_imports(root, wildcards=wildcards)
    for node, owner in bases.declarations(graph, module_id, package, _headers(root)):
        shadowed = type_parameters(node)
        for clause in node.named_children:
            if clause.type != "delegation_specifier" or clause.has_error:
                continue
            constructor = first_child_by_type(clause, "constructor_invocation")
            delegate = first_child_by_type(clause, "explicit_delegation")
            base = first_child_by_type(constructor or delegate or clause, "user_type")
            if base is None:
                continue
            names = [node_text(c) for c in base.named_children if c.type == "type_identifier"]
            if len(names) != 1 or names[0] in shadowed:
                continue
            name = names[0]
            scopes = () if wildcards else (package,)
            imported = name in imports
            if imported:
                target = imports[name]
                if not target:
                    continue
                namespace, _, name = target.rpartition(".")
                scopes = (namespace,)
            # A secondary constructor can invoke the superclass elsewhere.
            kind = None
            if constructor:
                kind = EdgeKind.INHERITS
            elif delegate:
                kind = EdgeKind.IMPLEMENTS
            bases.add(
                owner,
                name,
                make_location(base, graph.root_path),
                scopes,
                imported=imported,
                kind=kind,
            )
