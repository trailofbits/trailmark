"""Bind bare calls through source-visible Java superclass declarations."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TYPE_KINDS, CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text


class JavaInheritance:
    """Keep the written extends clause until every selected file is available."""

    def __init__(self) -> None:
        self.imports: dict[str, dict[str, str | None]] = {}
        self.wildcards: dict[str, set[str]] = {}
        self.extends: dict[SourceLocation, str] = {}
        self.without_body: set[SourceLocation] = set()

    def collect(
        self, root: Node, path: str, imports: dict[str, str | None], wildcards: set[str]
    ) -> None:
        self.imports[path] = imports
        self.wildcards[path] = wildcards
        for node in syntax_nodes(root, frozenset({"superclass", "method_declaration"})):
            if node.type == "method_declaration":
                if node.child_by_field_name("body") is None:
                    self.without_body.add(make_location(node, path))
                continue
            if node.parent is None:
                continue
            base = next((c for c in node.named_children if not c.is_extra), None)
            if base is not None and base.type == "generic_type":
                base = base.named_children[0]
            if base is not None:
                self.extends[make_location(node.parent, path)] = node_text(base)

    def link(self, graph: CodeGraph, packages: dict[str, str]) -> None:
        if self.extends:
            _Hierarchy(graph, packages, self).bind()


class _Hierarchy:
    def __init__(self, graph: CodeGraph, packages: dict[str, str], source: JavaInheritance) -> None:
        self.graph = graph
        self.packages = packages
        self.source = source
        self.owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
        counts = Counter(e.target_id for e in graph.edges if e.kind == EdgeKind.CONTAINS)
        self.interfaces = {e.source_id for e in graph.edges if e.kind == EdgeKind.IMPLEMENTS}
        self.types: dict[str, str | None] = {}
        self.methods: dict[tuple[str, str], list[CodeUnit]] = defaultdict(list)
        subclasses: list[CodeUnit] = []
        for unit in graph.nodes.values():
            owner = graph.nodes.get(self.owners.get(unit.id, ""))
            if owner is None:
                continue
            if unit.kind == NodeKind.METHOD and unit.return_type is not None:
                self.methods[owner.id, unit.name].append(unit)
            if unit.kind not in TYPE_KINDS or (
                owner.kind not in TYPE_KINDS and owner.kind != NodeKind.MODULE
            ):
                continue
            name = self._qualified(unit)
            self.types[name] = unit.id if counts[unit.id] == 1 and name not in self.types else None
            if unit.kind == NodeKind.CLASS and unit.location in source.extends:
                subclasses.append(unit)
        self.bases = {
            unit.id: self._base(unit) if self.types[self._qualified(unit)] else None
            for unit in subclasses
        }
        self.chains: dict[str, list[str] | None] = {}

    def _qualified(self, unit: CodeUnit) -> str:
        package = self.packages[unit.location.file_path]
        return f"{package}.{unit.id.partition(':')[2]}".lstrip(".")

    def _type_name(self, unit: CodeUnit, raw: str) -> str | None:
        """Lexical types shadow imports. A single-type import shadows the package."""
        if not all(p.replace("$", "_").isidentifier() for p in raw.split(".")):
            return None
        path = unit.location.file_path
        package = self.packages[path]
        first, dot, tail = raw.partition(".")
        imports = self.source.imports[path]
        scope = unit
        while True:
            if any(p.name == first for p in scope.type_parameters):
                return None
            scope = self.graph.nodes[self.owners[scope.id]]
            if scope.kind == NodeKind.MODULE:
                local = f"{package}.{first}".lstrip(".")
                if first in imports:
                    head = imports[first]
                    local_id = self.types.get(local)
                    if (
                        local_id
                        and local != head
                        and self.graph.nodes[local_id].location.file_path == path
                    ):
                        return None  # A top-level declaration conflicts with this import.
                elif local in self.types:
                    head = local
                else:
                    matches = [
                        f"{prefix}.{first}"
                        for prefix in self.source.wildcards[path]
                        if f"{prefix}.{first}" in self.types
                    ]
                    if len(matches) > 1:
                        return None
                    head = matches[0] if matches else (first if dot else local)
                break
            if scope.kind not in TYPE_KINDS:
                return None
            head = f"{self._qualified(scope)}.{first}"
            if head in self.types:
                break
            if unit.kind == NodeKind.CLASS and (
                scope.location in self.source.extends or scope.id in self.interfaces
            ):
                # A member type inherited by the enclosing class can hide an import.
                return None
        return head + dot + tail if head else None

    def _base(self, unit: CodeUnit) -> str | None:
        name = self._type_name(unit, self.source.extends[unit.location])
        if not name:
            return None
        base = self.types.get(name)
        if base is None or self.graph.nodes[base].kind != NodeKind.CLASS:
            return None
        package = self.packages[unit.location.file_path]
        current = self.graph.nodes[base]
        while current.kind in TYPE_KINDS:
            flags = dict(current.attributes)
            if (
                current.location.file_path not in self.source.imports
                or flags.get("java_private")
                and _top_level(current) != _top_level(unit)
                or (flags.get("java_package_private") or flags.get("java_protected"))
                and self.packages[current.location.file_path] != package
            ):
                return None
            current = self.graph.nodes[self.owners[current.id]]
        return base if current.kind == NodeKind.MODULE else None

    def _chain(self, owner: str) -> list[str] | None:
        """Require an inspected class chain. Interface dispatch is outside this pass."""
        if owner not in self.chains:
            chain = []
            seen = set()
            current: str | None = owner
            while current and current not in seen and current not in self.interfaces:
                seen.add(current)
                chain.append(current)
                if current not in self.bases:
                    self.chains[owner] = chain
                    break
                current = self.bases[current]
            else:
                self.chains[owner] = None
        return self.chains[owner]

    def bind(self) -> None:
        sites = {
            (site.caller_id, site.location): len(site.arguments)
            for site in self.graph.call_sites.values()
            if site.receiver is None and not site.gaps
        }
        for index, edge in enumerate(self.graph.edges):
            if edge.kind == EdgeKind.INHERITS and edge.source_id in self.bases:
                self.graph.edges[index] = self._inheritance(edge)
                continue
            if edge.kind != EdgeKind.CALLS:
                continue
            attrs = dict(edge.attributes)
            name = attrs.get("bare_name")
            count = sites.get((edge.source_id, edge.location))
            if not isinstance(name, str) or attrs.get("binding_blocked") or count is None:
                continue
            caller = self.graph.nodes[edge.source_id]
            while caller.kind == NodeKind.FUNCTION and caller.id in self.owners:
                caller = self.graph.nodes[self.owners[caller.id]]
            owner = self.owners.get(caller.id)
            if owner is not None and owner in self.bases:
                self.graph.edges[index] = self._invocation(edge, owner, caller, name, count)

    def _inheritance(self, edge: CodeEdge) -> CodeEdge:
        """Prevent a later unqualified linking pass from selecting an unrelated type."""
        target = self.bases[edge.source_id]
        if target is None:
            raw = self.source.extends[self.graph.nodes[edge.source_id].location]
            target = f"{edge.source_id.partition(':')[0]}:{raw}"
            if target in self.graph.nodes:
                target += "@base"
        if target == edge.target_id:
            return edge
        return replace(
            edge, target_id=target, attributes=(*edge.attributes, ("exact_target", True))
        )

    def _invocation(
        self, edge: CodeEdge, owner: str, caller: CodeUnit, name: str, count: int
    ) -> CodeEdge:
        """Search the class hierarchy before consulting an enclosing class."""
        chain = self._chain(owner)
        local = self.methods.get((owner, name), [])
        if local and (chain is None or not any((base, name) in self.methods for base in chain[1:])):
            # Leave unrelated local calls, including varargs, to the lexical binder.
            return edge
        if chain is None:
            return _unresolved(edge, owner, name)
        packages: set[str] = set()
        matches: list[CodeUnit] = []
        declared = False
        for current in chain:
            package = self.packages[self.graph.nodes[current].location.file_path]
            packages.add(package)
            methods = self.methods.get((current, name), ())
            declared |= bool(methods)
            for method in methods:
                flags = dict(method.attributes)
                if current != owner and (
                    flags.get("java_private")
                    or flags.get("java_package_private")
                    and len(packages) != 1
                ):
                    continue
                if method.id not in self.graph.parameter_bindings:
                    return _unresolved(edge, owner, name)
                if len(method.parameters) != count:
                    continue
                if matches and (
                    self.owners[matches[-1].id] == current
                    or self._signature(matches[0]) != self._signature(method)
                ):
                    return _unresolved(edge, owner, name)
                matches.append(method)
        if not matches:
            # A nested class can still call a lexical method when the complete
            # superclass hierarchy supplies no declaration of that name.
            enclosing = self.graph.nodes.get(edge.target_id)
            if (
                not declared
                and enclosing
                and enclosing.kind == NodeKind.METHOD
                and enclosing.return_type
            ):
                return edge
            return _unresolved(edge, owner, name)
        target = matches[0]
        if target.location in self.source.without_body or (
            dict(caller.attributes).get("java_static")
            and not dict(target.attributes).get("java_static")
        ):
            return _unresolved(edge, owner, name)
        if target.id == edge.target_id and self.owners[target.id] == owner:
            return edge
        return replace(edge, target_id=target.id, confidence=EdgeConfidence.INFERRED)

    def _signature(self, method: CodeUnit) -> tuple[str, ...]:
        """Do not collapse overloads on unrelated reference types with the same spelling."""
        result = []
        for parameter in method.parameters:
            typ = parameter.type_ref
            if typ is None or typ.generic_args:
                return (method.id,)
            name = typ.name.rstrip("[]")
            if name in {"boolean", "byte", "char", "double", "float", "int", "long", "short"}:
                result.append(typ.name)
            else:
                target = self._type_name(method, name)
                if target is None:
                    return (method.id,)
                result.append(f"{target}{typ.name[len(name) :]}")
        return tuple(result)


def _top_level(unit: CodeUnit) -> str:
    module, _, classes = unit.id.partition(":")
    return f"{module}:{classes.partition('.')[0]}"


def _unresolved(edge: CodeEdge, owner: str, name: str) -> CodeEdge:
    return replace(edge, target_id=f"{owner}.{name}@inherited", confidence=EdgeConfidence.UNCERTAIN)
