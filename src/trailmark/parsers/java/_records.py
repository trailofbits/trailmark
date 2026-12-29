"""Keep generated record methods from resolving to unrelated source bodies."""

from dataclasses import replace

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TYPE_KINDS, CodeUnit, NodeKind
from trailmark.parsers._java_inheritance import JavaInheritance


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
        signature = (member.name, len(member.parameters))
        if signatures and signature in signatures:
            # A component named equals also has a zero-argument accessor.
            if signature == ("equals", 1):
                arg = member.parameters[0].type_ref
                if arg is None or arg.name not in {"Object", "java.lang.Object"}:
                    continue
            signatures.remove(signature)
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


class RecordScope:
    """Select inspected record constructors and interfaces in the caller's scope."""

    def __init__(
        self, graph: CodeGraph, parents: dict[str, str], records: set[str], source: JavaInheritance
    ) -> None:
        self.graph = graph
        self.parents = parents
        self.records = records
        self.names = {graph.nodes[key].name for key in records}
        self.source = source
        self.types: dict[str, str | None] = {}
        self.nested: set[str] = set()
        self.nested_names: set[str] = set()
        for unit in graph.nodes.values():
            if unit.kind not in TYPE_KINDS:
                continue
            owner = graph.nodes.get(parents.get(unit.id, ""))
            if owner is None:
                continue
            if owner.kind != NodeKind.MODULE:
                self.nested.add(unit.id)
                self.nested_names.add(unit.name)
                continue
            package = dict(owner.attributes).get("java_package", "")
            key = f"{package}.{unit.name}".lstrip(".")
            self.types[key] = unit.id if key not in self.types else None

    def _accessible(self, key: str, package: str) -> str | None:
        target = self.types.get(key)
        if (
            target
            and key.rpartition(".")[0] != package
            and dict(self.graph.nodes[target].attributes).get("java_package_private")
        ):
            return None
        return target

    def _top_level(self, edge: CodeEdge, name: str) -> str | None:
        """Single-type imports and the current package precede on-demand imports."""
        module = self.graph.nodes[edge.source_id.partition(":")[0]]
        package = str(dict(module.attributes).get("java_package", ""))
        path = self.graph.nodes[edge.source_id].location.file_path
        if "." in name:
            return self._accessible(name, package)
        imports = self.source.imports.get(path)
        if imports is None:
            return None  # Import collection skipped a recovered syntax tree.
        local = f"{package}.{name}".lstrip(".")
        if name in imports:
            key = imports[name]
            same_file = self.types.get(local)
            if (
                same_file
                and key != local
                and self.graph.nodes[same_file].location.file_path == path
            ):
                return None
            return self._accessible(key, package) if key else None
        if local in self.types:
            return self.types[local]
        match = None
        for prefix in self.source.wildcards.get(path, ()):
            key = f"{prefix}.{name}"
            if key in self.types and self.types[key] is None:
                return None  # A duplicate declaration is not an absent declaration.
            if target := self._accessible(key, package):
                if match:
                    return None
                match = target
        return match

    def _nested_visible(self, edge: CodeEdge, target: CodeUnit) -> bool:
        scope = self.graph.nodes[self.parents[target.id]]
        owner = edge.source_id
        while owner and owner != scope.id:
            owner = self.parents.get(owner, "")
        if not owner:
            return False
        if scope.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
            end = self.graph._parse_state.java_record_block_ends.get(target.location)  # noqa: SLF001
            if end is None or edge.location is None:
                return False
            start = (target.location.start_line, target.location.start_col or 0)
            position = (edge.location.start_line, edge.location.start_col or 0)
            return start <= position < end
        return True

    def constructor_types(self, edge: CodeEdge, name: str, candidates: list[str]) -> list[str]:
        if name not in self.names:
            return candidates
        if name in self.nested_names:
            for key in candidates:
                if key not in self.nested:
                    continue
                if self._nested_visible(edge, self.graph.nodes[key]):
                    return candidates if len(candidates) == 1 else []
                # Local declarations outside the block never shadow an import.
                # Member types can also be inherited or imported statically.
                if self.graph.nodes[self.parents[key]].kind in TYPE_KINDS:
                    return []
        target = self._top_level(edge, name)
        return [target] if target and target in self.records else []

    def interface_edge(self, edge: CodeEdge) -> CodeEdge:
        name = dict(edge.attributes).get("java_record_interface")
        if edge.source_id not in self.records or not isinstance(name, str):
            return edge
        if edge.target_id in self.nested:
            target = self.graph.nodes[edge.target_id]
            if target.kind == NodeKind.INTERFACE and self._nested_visible(edge, target):
                return edge
        else:
            resolved = self._top_level(edge, name)
            if resolved and self.graph.nodes[resolved].kind == NodeKind.INTERFACE:
                return replace(edge, target_id=resolved)
        unresolved = f"{edge.source_id.partition(':')[0]}:{name}"
        if unresolved in self.graph.nodes:
            unresolved += "@base"
        return replace(
            edge, target_id=unresolved, attributes=(*edge.attributes, ("exact_target", True))
        )
