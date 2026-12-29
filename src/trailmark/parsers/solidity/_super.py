"""Resolve Solidity super calls only along a verified single inheritance chain."""

from collections import defaultdict
from dataclasses import replace

from tree_sitter import Node

from trailmark.models import CodeEdge, CodeGraph, CodeUnit, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parsers.solidity._libraries import import_targets, member_call, method_arity


def link_imported_bases(root: Node, path: str, graph: CodeGraph) -> None:
    """Use inspected relative imports, including namespaces and a single plain import."""
    if not any(e.kind == EdgeKind.INHERITS for e in graph.edges):
        return
    names: dict[str, str | None] = {}
    namespaces: dict[str, str | None] = {}
    plain = []
    for node in root.named_children:
        if node.type != "import_directive":
            continue
        module, imported = import_targets(node, path)
        if not imported:
            plain.append(module)
        for name, target in imported:
            if name in names:
                namespaces.pop(name, None)
            elif node.child_by_field_name("import_name") is None:
                namespaces[name] = module
            names[name] = target if name not in names else None
    for index, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.INHERITS or edge.target_id in graph.nodes:
            continue
        name = edge.target_id.rsplit(":", 1)[-1]
        target = names.get(name)
        namespace, separator, base = name.partition(".")
        if separator:
            module = namespaces.get(namespace)
            target = f"{module}:{base}" if module else None
        elif name not in names and len(plain) == 1 and plain[0]:
            target = f"{plain[0]}:{name}"
        if target is not None:
            graph.edges[index] = replace(
                edge, target_id=target, attributes=(*edge.attributes, ("exact_target", True))
            )


def super_call(edge: CodeEdge, site: Node) -> CodeEdge:
    """Retain the member and positional arity for a second look after directory merging."""
    member = member_call(site)
    if member is None:
        # Named arguments and syntax recovery have no verified positional arity.
        attributes = (("binding_blocked", True),)
    else:
        _, name, count = member
        attributes = (("solidity_super_method", name), ("solidity_arguments", count))
    return replace(edge, confidence=EdgeConfidence.UNCERTAIN, attributes=attributes)


class _Hierarchy:
    def __init__(self, graph: CodeGraph) -> None:
        self.owners = {}
        self.bases: dict[str, list[str]] = defaultdict(list)
        self.contracts = {n.id for n in graph.nodes.values() if n.kind == NodeKind.CONTRACT}
        self.methods: dict[tuple[str, str, int], list[CodeUnit]] = defaultdict(list)
        self.unknown: set[str] = set()
        for edge in graph.edges:
            if edge.kind == EdgeKind.CONTAINS:
                self.owners[edge.target_id] = edge.source_id
            elif edge.kind == EdgeKind.INHERITS:
                self.bases[edge.source_id].append(edge.target_id)
                if edge.target_id.partition(":")[0] != edge.source_id.partition(":")[
                    0
                ] and not dict(edge.attributes).get("exact_target"):
                    # A directory-wide name match does not establish import visibility.
                    self.unknown.add(edge.source_id)
        for unit in graph.nodes.values():
            if unit.kind == NodeKind.METHOD:
                key = self.owners.get(unit.id, ""), unit.name, method_arity(unit)
                self.methods[key].append(unit)

        # The same inherited body can dispatch to different contracts when
        # deployed through a descendant with multiple bases.
        pending = [owner for owner, bases in self.bases.items() if len(bases) > 1]
        visited = set()
        while pending:
            owner = pending.pop()
            if owner not in visited:
                visited.add(owner)
                pending.extend(self.bases.get(owner, ()))
        self.unknown.update(visited)

    def target(self, owner: str, name: str, arity: int) -> str | None:
        """Check the full lineage before accepting its nearest matching implementation."""
        selected = None
        seen = set()
        while owner in self.contracts and owner not in self.unknown and owner not in seen:
            seen.add(owner)
            if owner not in self.bases:
                return selected.id if selected is not None else None
            (owner,) = self.bases[owner]
            candidates = self.methods.get((owner, name, arity))
            if not candidates:
                continue
            if len(candidates) != 1:
                return None
            (method,) = candidates
            if selected is None:
                attrs = dict(method.attributes)
                if attrs.get("solidity_visibility") not in {"public", "internal"} or attrs.get(
                    "solidity_declaration_kind"
                ):
                    return None
                selected = method
            elif len(selected.parameters) != arity or tuple(
                p.type_ref for p in selected.parameters
            ) != tuple(p.type_ref for p in method.parameters):
                # Choosing between same-arity overloads would require argument types.
                return None
        return None


def resolve_super_calls(graph: CodeGraph) -> None:
    """Recheck even previously resolved edges as other files add possible descendants."""
    hierarchy = None
    cache = {}
    for index, edge in enumerate(graph.edges):
        if edge.kind != EdgeKind.CALLS:
            continue
        attrs = dict(edge.attributes)
        name = attrs.get("solidity_super_method")
        arity = attrs.get("solidity_arguments")
        if not isinstance(name, str) or not isinstance(arity, int):
            continue
        if hierarchy is None:
            hierarchy = _Hierarchy(graph)
        key = hierarchy.owners.get(edge.source_id, ""), name, arity
        if key not in cache:
            cache[key] = hierarchy.target(*key)
        target = cache[key]
        if target is None:
            attrs["binding_blocked"] = True
        else:
            attrs.pop("binding_blocked", None)
        graph.edges[index] = replace(
            edge,
            target_id=target or f"super.{name}",
            confidence=EdgeConfidence.INFERRED if target else EdgeConfidence.UNCERTAIN,
            attributes=tuple(attrs.items()),
        )
