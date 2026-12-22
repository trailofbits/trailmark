"""Resolve Miden imports only in an inspected tree of module declarations."""

from collections import Counter
from pathlib import Path

from tree_sitter import Node

from trailmark.models._replace import replace
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import make_location, node_text, planned_source


def record_modules(root: Node, file_path: str, module: str, graph: CodeGraph) -> None:
    """Tie module declarations to selected files, and invocation prefixes to unique uses."""
    if root.has_error:
        return
    path = Path(file_path)
    declarations: dict[str, list[Node]] = {}
    imports: dict[str, list[str]] = {}
    for child in root.named_children:
        if child.type == "module_decl" and (name := child.child_by_field_name("name")):
            declarations.setdefault(node_text(name), []).append(child)
        elif child.type in {"import", "reexport"} and (item := child.child_by_field_name("path")):
            target = node_text(item).removeprefix("::")
            imports.setdefault(target.rsplit("::", 1)[-1], []).append(target)
    if path.name == "mod.masm":
        _declared_children(path, module, declarations, graph)
    for i, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS or dict(edge.attributes).get("opcode") not in {
            "exec",
            "call",
        }:
            continue
        alias, sep, method = edge.target_id.partition("::")
        targets = imports.get(alias, [])
        if sep and "::" not in method and len(targets) == 1 and alias not in declarations:
            graph.edges[i] = replace(edge, attributes=(*edge.attributes, ("masm_use", targets[0])))


def _declared_children(
    path: Path, module: str, declarations: dict[str, list[Node]], graph: CodeGraph
) -> None:
    for name, nodes in declarations.items():
        if len(nodes) != 1 or not name.isidentifier():
            continue
        choices = (path.parent / f"{name}.masm", path.parent / name / "mod.masm")
        selected = [match for p in choices if (match := planned_source(str(p)))]
        if len(selected) != 1 or selected[0][1] != "masm" or selected[0][0] == module:
            continue
        node = nodes[0]
        graph.edges.append(
            CodeEdge(
                module,
                selected[0][0],
                EdgeKind.IMPORTS,
                location=make_location(node, str(path)),
                attributes=(
                    ("masm_module", name),
                    ("masm_public", node.child_by_field_name("visibility") is not None),
                ),
            )
        )


def _import_target(
    module: str,
    path: str,
    parents: dict[str, str],
    public: dict[tuple[str, str], str],
    graph: CodeGraph,
) -> str | None:
    """Follow a package-relative public path from the caller's module tree."""
    while module in parents:
        module = parents[module]
    root = Path(graph.nodes[module].location.file_path)
    if root.name != "mod.masm":
        return None
    folder = root.parent.parent if root.parent.name == "asm" else root.parent
    if not folder.is_relative_to(graph.root_path) or folder == Path(graph.root_path):
        return None
    parts = path.split("::")
    if parts.count(folder.name) != 1:
        return None
    boundary = parts.index(folder.name) + 1
    # The snapshot may begin inside a package namespace. Check every
    # overlapping path segment, not just the final directory name.
    relative = folder.relative_to(graph.root_path).parts
    overlap = min(len(relative), boundary)
    if tuple(parts[boundary - overlap : boundary]) != relative[-overlap:]:
        return None
    children = parts[boundary:]
    if not children:
        return None
    for name in children:
        child = public.get((module, name))
        if child is None:
            return None
        module = child
    return module


def link_module_calls(graph: CodeGraph) -> None:
    """Require both endpoints in one module tree and a unique public procedure."""
    # An unqualified exec names a procedure in this module. A matching
    # private declaration in another file cannot satisfy it.
    parents: dict[str, str] = {}
    public: dict[tuple[str, str], str] = {}
    owners: dict[str, str] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS:
            owners[edge.target_id] = edge.source_id
        if edge.kind != EdgeKind.IMPORTS or edge.target_id not in graph.nodes:
            continue
        attrs = dict(edge.attributes)
        name = attrs.get("masm_module")
        if isinstance(name, str):
            parents[edge.target_id] = edge.source_id
            if attrs.get("masm_public"):
                public[edge.source_id, name] = edge.target_id
    counts = Counter(e.target_id for e in graph.edges if e.kind == EdgeKind.CONTAINS)
    for i, edge in enumerate(graph.edges):
        attrs = dict(edge.attributes)
        path = attrs.get("masm_use")
        if edge.kind != EdgeKind.CALLS or not isinstance(path, str):
            continue
        target = _import_target(owners[edge.source_id], path, parents, public, graph)
        if target is None:
            continue
        unit = graph.nodes.get(f"{target}:{edge.target_id.rsplit('::', 1)[-1]}")
        if (
            unit is None
            or unit.kind != NodeKind.FUNCTION
            or dict(unit.attributes).get("masm_role") != "public"
            or counts[unit.id] != 1
        ):
            continue
        attrs["binding_blocked"] = False
        graph.edges[i] = replace(
            edge,
            target_id=unit.id,
            confidence=EdgeConfidence.INFERRED,
            attributes=tuple(attrs.items()),
        )
