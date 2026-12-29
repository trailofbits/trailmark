"""Dart superclass and interface clauses, with explicit local library imports."""

from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node

from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation
from trailmark.parsers._common import first_child_by_type, node_text
from trailmark.parsers._nominal import NominalBases, type_parameters
from trailmark.parsers.dart._return_receivers import _IMPORT


def _headers(root: Node) -> Iterator[tuple[Node, str, bool]]:
    for node in root.named_children:
        if node.type not in {
            "class_definition",
            "type_alias",
            "enum_declaration",
            "mixin_declaration",
        }:
            continue
        name = first_child_by_type(
            node, "type_identifier" if node.type == "type_alias" else "identifier"
        )
        if name is not None:
            text = node_text(name)
            yield node, text, not text.startswith("_")


def _imports(root: Node, path: Path) -> dict[str, tuple[str, ...]]:
    scopes: dict[str, set[str]] = {}
    blocked = set()
    for node in root.named_children:
        if node.type != "import_or_export":
            continue
        match = _IMPORT.fullmatch(node_text(node).strip())
        if not match:
            return {}
        uri, prefix = match[2], match[3] or ""
        if prefix == "_" or ":" in uri or not uri.endswith(".dart") or Path(uri).is_absolute():
            blocked.add(prefix)
            continue
        scopes.setdefault(prefix, set()).add(str((path.parent / uri).resolve()))
    return {prefix: tuple(paths) for prefix, paths in scopes.items() if prefix not in blocked}


def _types(clause: Node) -> Iterator[list[Node]]:
    # Dart stores prefix, nominal name and generic arguments as siblings.
    parts = []
    for child in clause.children:
        if child.type == "mixins":
            break
        if child.type == ",":
            if parts:
                yield parts
                parts = []
        elif child.type in {"type_identifier", "type_arguments"}:
            parts.append(child)
    if parts:
        yield parts


def collect_bases(bases: NominalBases, graph: CodeGraph, module_id: str, root: Node) -> None:
    if any(c.type.startswith("part") for c in root.named_children):
        return
    path = Path(graph.root_path)
    imports = _imports(root, path)
    # A re-export can introduce a second candidate unknown to a direct-import index.
    reexports = any(
        child.type == "import_or_export" and first_child_by_type(child, "library_export")
        for child in root.named_children
    )
    scope = None if reexports else str(path.resolve())
    for node, owner in bases.declarations(graph, module_id, scope, _headers(root)):
        shadowed = type_parameters(node)
        for field, kind in (("superclass", EdgeKind.INHERITS), ("interfaces", EdgeKind.IMPLEMENTS)):
            clause = node.child_by_field_name(field)
            if clause is None or clause.has_error:
                continue
            for parts in _types(clause):
                names = [node_text(c) for c in parts if c.type == "type_identifier"]
                if len(names) not in {1, 2} or names[0] in shadowed:
                    continue
                prefix = names[0] if len(names) == 2 else ""
                first, last = parts[0].start_point, parts[-1].end_point
                location = SourceLocation(
                    graph.root_path, first.row + 1, last.row + 1, first.column, last.column
                )
                bases.add(
                    owner,
                    names[-1],
                    location,
                    imports.get(prefix, ()),
                    imported=bool(prefix),
                    kind=kind,
                )
