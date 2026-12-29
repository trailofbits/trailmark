"""Keep generated record methods from resolving to unrelated source bodies."""

from dataclasses import replace

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind


def guard_implicit_methods(graph: CodeGraph) -> None:
    """An implicit accessor takes precedence over an outer method or another arity."""
    implicit = {
        u.id: {(p.name, 0) for p in u.parameters}
        | {("equals", 1), ("hashCode", 0), ("toString", 0)}
        for u in graph.nodes.values()
        if u.kind == NodeKind.CLASS and dict(u.attributes).get("java_record")
    }
    if not implicit:
        return
    parents = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    for member in graph.nodes.values():
        if member.kind != NodeKind.METHOD or member.return_type is None:
            continue
        signatures = implicit.get(parents.get(member.id, ""))
        if signatures and (member.name, len(member.parameters)) in signatures:
            if member.name == "equals":
                arg = member.parameters[0].type_ref
                if arg is None or arg.name not in {"Object", "java.lang.Object"}:
                    continue
            signatures.remove((member.name, len(member.parameters)))
    arities = {(s.caller_id, s.location): len(s.arguments) for s in graph.call_sites.values()}
    for index, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS or edge.location is None:
            continue
        name = dict(edge.attributes).get("bare_name")
        if not isinstance(name, str):
            continue
        arity = arities.get((edge.source_id, edge.location))
        owner = parents.get(edge.source_id)
        while owner:
            if owner in implicit and (name, arity) in implicit[owner]:
                graph.edges[index] = replace(
                    edge,
                    target_id=f"{edge.source_id}.$binding.{name}",
                    confidence=EdgeConfidence.UNCERTAIN,
                    attributes=(
                        *edge.attributes,
                        ("binding_blocked", True),
                        ("binding_reason", "implicit_record_method"),
                    ),
                )
                break
            if owner == parents.get(edge.target_id):
                break
            owner = parents.get(owner)


def _visible(
    graph: CodeGraph, parents: dict[str, str], edge: CodeEdge, target: CodeUnit, name: str
) -> bool:
    """Keep the global simple-name index from capturing a different declaration."""
    scope = graph.nodes[parents[target.id]]
    if scope.kind != NodeKind.MODULE:
        # A local or member declaration needs a lexical owner in common.
        owner = edge.source_id
        while owner and owner != scope.id:
            owner = parents.get(owner, "")
        if not owner:
            return False
        if scope.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
            end = graph._parse_state.java_record_block_ends.get(target.location)  # noqa: SLF001
            if end is None or edge.location is None:
                return False
            start = (target.location.start_line, target.location.start_col or 0)
            position = (edge.location.start_line, edge.location.start_col or 0)
            return start <= position < end
        return True

    module = graph.nodes[edge.source_id.partition(":")[0]]
    package = str(dict(module.attributes).get("java_package", ""))
    target_package = str(dict(scope.attributes).get("java_package", ""))
    if package != target_package and dict(target.attributes).get("java_package_private"):
        return False
    expected = f"{target_package}.{target.name}".lstrip(".")
    if "." in name:
        return name == expected
    facts = graph.error_evidence.get(edge.source_id)
    imports = {path for alias, path in facts.imports if alias == name} if facts else set()
    return imports == {expected} if imports else package == target_package


def guard_record_scope(graph: CodeGraph, parents: dict[str, str], records: set[str]) -> None:
    """Validate existing candidates only. Never guess a constructor or an interface."""
    for index, edge in enumerate(graph.edges):
        if edge.kind == EdgeKind.IMPLEMENTS and edge.source_id in records:
            name = dict(edge.attributes).get("java_record_interface")
            target = graph.nodes.get(edge.target_id)
            if not isinstance(name, str) or target is None:
                continue
            if target.kind != NodeKind.INTERFACE or not _visible(
                graph, parents, edge, target, name
            ):
                unresolved = f"{edge.source_id.partition(':')[0]}:{name}"
                if unresolved in graph.nodes:
                    unresolved += "@base"
                graph.edges[index] = replace(
                    edge,
                    target_id=unresolved,
                    attributes=(*edge.attributes, ("exact_target", True)),
                )
        elif edge.kind == EdgeKind.CALLS and parents.get(edge.target_id) in records:
            name = dict(edge.attributes).get("constructor_type")
            if not isinstance(name, str) or name in {"this", "super"}:
                continue
            record = graph.nodes[parents[edge.target_id]]
            if not _visible(graph, parents, edge, record, name):
                graph.edges[index] = replace(
                    edge,
                    target_id=f"{edge.source_id}.$constructor.{name}",
                    confidence=EdgeConfidence.UNCERTAIN,
                    attributes=(*edge.attributes, ("binding_blocked", True)),
                )
