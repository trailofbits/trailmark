"""Resolve C# base lists in the namespace and using scope of each declaration."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._common import first_child_by_type, node_text


@dataclass(frozen=True)
class _Name:
    path: str
    arity: int = 0


def _name(node: Node) -> _Name | None:
    """Retain the arity of a constructed base without indexing its arguments as bases."""
    if node.has_error or node.type not in {
        "identifier",
        "generic_name",
        "qualified_name",
        "alias_qualified_name",
    }:
        return None
    last = node.child_by_field_name("name") or node
    arguments = first_child_by_type(last, "type_argument_list")
    path = node_text(node)
    arity = 0
    if arguments:
        path = path.removesuffix(node_text(arguments))
        arity = 1 + sum(child.type == "," for child in arguments.children)
    path = "".join(path.split())
    if not all(part.isidentifier() for part in path.replace("::", ".").split(".")):
        return None
    return _Name(path, arity)


@dataclass(frozen=True)
class _Using:
    alias: str
    target: _Name | None


@dataclass(frozen=True)
class _Declaration:
    unit: CodeUnit
    restricted: bool
    protected: bool


@dataclass
class BaseScope:
    """One compilation unit or namespace body. Reopened namespaces have separate usings."""

    index: BaseTypes
    path: str = ""
    parent: BaseScope | None = None
    usings: list[_Using] = field(default_factory=list)
    targets: dict[str, list[_Name | None]] | None = None

    def namespace(self, node_id: str) -> BaseScope:
        path = node_id.partition(":")[2]
        prefix = path
        while prefix and prefix not in self.index.namespaces:
            self.index.namespaces.add(prefix)
            prefix = prefix.rpartition(".")[0]
        return BaseScope(self.index, path, self)

    def using(self, node: Node) -> None:
        alias = node.child_by_field_name("name")
        parts = [c for c in node.named_children if c.type != "comment" and c != alias]
        target = (
            _name(parts[0]) if len(parts) == 1 and not first_child_by_type(node, "static") else None
        )
        uses = self.index.globals if first_child_by_type(node, "global") else self.usings
        uses.append(_Using(node_text(alias) if alias else "", target))

    def directives(self, owner: CodeUnit) -> dict[str, list[_Name | None]]:
        """Resolve each directive once, with outer directives but without its peers."""
        if self.targets is None:
            self.targets = {}
            uses = self.usings if self.path else [*self.usings, *self.index.globals]
            for use in uses:
                actual = (
                    self.index.lookup(use.target, owner, self.path, self.parent)
                    if use.target
                    else None
                )
                self.targets.setdefault(use.alias, []).append(actual)
        return self.targets

    def declare(self, node: Node, unit: CodeUnit) -> int:
        """Number fragments of this file-local ID independently of source byte positions."""
        self.index.scopes[unit.id] = self
        parts = self.index.parts.setdefault(unit.id, [])
        parts.append(unit)
        modifiers = {node_text(c) for c in node.children if c.type == "modifier"}
        if "file" in modifiers or unit.id.rpartition(".")[0] in self.index.file_local:
            self.index.file_local.add(unit.id)
        parent = node.parent.parent if node.parent else None
        restricted = (
            parent is not None
            and parent.type in {"class_declaration", "struct_declaration"}
            and ("private" in modifiers or not modifiers & {"public", "internal"})
        )
        name = _Name(unit.id.partition(":")[2], len(unit.type_parameters))
        self.index.types.setdefault(name, []).append(
            _Declaration(unit, restricted, "protected" in modifiers)
        )
        bases = first_child_by_type(node, "base_list")
        if bases and not bases.has_error and unit.kind != NodeKind.ENUM:
            first = True
            for child in bases.named_children:
                if child.type in {"comment", "argument_list"}:
                    continue
                if base := _name(child):
                    self.index.references.setdefault(unit.id, []).append((self, base, first))
                first = False
        return len(parts) - 1


@dataclass
class BaseTypes:
    """One parse's declarations, including global usings from later files."""

    namespaces: set[str] = field(default_factory=set)
    globals: list[_Using] = field(default_factory=list)
    types: dict[_Name, list[_Declaration]] = field(default_factory=dict)
    references: dict[str, list[tuple[BaseScope, _Name, bool]]] = field(default_factory=dict)
    parts: dict[str, list[CodeUnit]] = field(default_factory=dict)
    file_local: set[str] = field(default_factory=set)
    parents: dict[str, str] = field(default_factory=dict)
    scopes: dict[str, BaseScope] = field(default_factory=dict)
    exception_bases: dict[str, str] = field(default_factory=dict)

    def _ancestors(self, path: str) -> Iterator[str]:
        seen = {path}
        while path in self.parents and self.parents[path] not in seen:
            path = self.parents[path]
            seen.add(path)
            yield path

    def _declared(self, name: _Name, owner: CodeUnit) -> list[CodeUnit]:
        visible = [
            entry
            for entry in self.types.get(name, ())
            if entry.unit.id not in self.file_local
            or entry.unit.location.file_path == owner.location.file_path
        ]
        if any(entry.unit.id in self.file_local for entry in visible):
            visible = [entry for entry in visible if entry.unit.id in self.file_local]
        enclosing = name.path.rpartition(".")[0]
        nested = owner.id.partition(":")[2]
        return [
            entry.unit
            for entry in visible
            if not entry.restricted
            or nested.startswith(enclosing + ".")
            or (entry.protected and enclosing in self._ancestors(nested.rpartition(".")[0]))
        ]

    def lookup(
        self, name: _Name, owner: CodeUnit, prefix: str, scope: BaseScope | None
    ) -> _Name | None:
        """Bind the first component before following a qualified name (C# §7.7)."""
        alias, qualified, path = name.path.rpartition("::")
        if alias == "global":
            return _Name(path, name.arity)
        head, dot, tail = path.partition(".")
        arity = 0 if dot else name.arity
        while True:
            uses: dict[str, list[_Name | None]] = {}
            if scope is not None and scope.path == prefix:
                uses = scope.directives(owner)
                scope = scope.parent
            aliases = uses.get(alias or head, []) if alias or not arity else []
            candidate = _Name(f"{prefix}.{head}".lstrip("."), arity)
            if not qualified and (
                (not arity and candidate.path in self.namespaces)
                or self._declared(candidate, owner)
            ):
                if aliases:
                    return None
                return _Name(candidate.path + dot + tail, name.arity)
            if not qualified:
                for parent in self._ancestors(prefix):
                    if self._declared(_Name(f"{parent}.{head}", arity), owner):
                        return _Name(f"{parent}.{path}", name.arity)
            if aliases:
                if len(aliases) != 1 or not (actual := aliases[0]):
                    return None
                if not (dot or qualified):
                    return actual
                if actual.arity or (
                    qualified and actual.path != "System" and actual.path not in self.namespaces
                ):
                    return None
                return _Name(actual.path + "." + (path if qualified else tail), name.arity)
            if not qualified:
                # A framework base can be relevant to a catch even without an inspected
                # declaration. Keep its namespace distinct from local namesakes.
                if not prefix and head == "System" and not arity:
                    return _Name(path, name.arity)
                imports: set[str] = set()
                for namespace in uses.get("", ()):
                    if namespace == _Name("System") and not arity and head.endswith("Exception"):
                        imports.add("System")
                        continue
                    if namespace is None or namespace.path not in self.namespaces:
                        return None
                    if self._declared(_Name(f"{namespace.path}.{head}", arity), owner):
                        imports.add(namespace.path)
                if imports:
                    if len(imports) != 1:
                        return None
                    return _Name(f"{imports.pop()}.{path}", name.arity)
            if not prefix:
                return None
            prefix = prefix.rpartition(".")[0]

    def _edges(self, owner: CodeUnit, graph: CodeGraph) -> list[CodeEdge]:
        prefix = owner.id.partition(":")[2].rpartition(".")[0]
        edges: dict[str, CodeEdge] = {}
        for scope, name, first in self.references[owner.id]:
            if not name.arity and any(
                p.name == name.path.partition(".")[0] for p in owner.type_parameters
            ):
                continue
            resolved = self.lookup(name, owner, prefix, scope)
            if resolved is None:
                continue
            types = self._declared(resolved, owner)
            if (
                first
                and owner.kind == NodeKind.CLASS
                and not types
                and len(self.parts[owner.id]) == 1
                and not resolved.arity
                and resolved.path.rpartition(".")[0] == "System"
                and resolved.path.endswith("Exception")
            ):
                self.exception_bases[owner.id] = resolved.path
            if not types or (
                len(types) > 1
                and (
                    len({t.kind for t in types}) > 1
                    or not all(dict(t.attributes).get("csharp_partial") for t in types)
                )
            ):
                continue
            if types[0].kind == NodeKind.INTERFACE:
                kind = (
                    EdgeKind.INHERITS if owner.kind == NodeKind.INTERFACE else EdgeKind.IMPLEMENTS
                )
            elif first and types[0].kind == owner.kind == NodeKind.CLASS:
                kind = EdgeKind.INHERITS
            else:
                continue
            for target in types:
                current = graph.nodes.get(target.id)
                if (
                    current is not None
                    and target.id != owner.id
                    and current.kind == target.kind
                    and len(current.type_parameters) == resolved.arity
                ):
                    if target.kind == NodeKind.CLASS:
                        self.parents[owner.id.partition(":")[2]] = resolved.path
                    edges[target.id] = CodeEdge(
                        source_id=owner.id,
                        target_id=target.id,
                        kind=kind,
                        confidence=EdgeConfidence.INFERRED,
                        attributes=(("exact_target", True),),
                    )
        return list(edges.values())

    def link_exceptions(self, graph: CodeGraph) -> None:
        """Preserve external parents for catch matching without inventing source edges."""
        for key, base in self.exception_bases.items():
            unit = graph.nodes[key]
            graph.nodes[key] = replace(
                unit, attributes=(*unit.attributes, ("csharp_exception_base", base))
            )

        # Bind throws and catches where they were written. Two files can use the same
        # alias for different types, or a namespace can hide an imported class.
        owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
        for key, unit in graph.nodes.items():
            if not unit.exception_events:
                continue
            parent = owners.get(key)
            while parent and parent not in self.scopes:
                parent = owners.get(parent)
            if not parent or len(self.parts.get(parent, ())) > 1:
                continue
            owner = graph.nodes[parent]
            prefix = parent.partition(":")[2]
            names = {t.name for event in unit.exception_events for t in event.types}
            imports = []
            for spelling in sorted(names):
                resolved = self.lookup(_Name(spelling), owner, prefix, self.scopes[parent])
                if resolved and resolved.path != spelling and not resolved.arity:
                    imports.append((spelling, resolved.path))
            if imports:
                graph.error_evidence[key] = replace(
                    graph.error_evidence[key], imports=tuple(imports)
                )

    def link(self, graph: CodeGraph) -> None:
        """Attach the resolved bases immediately after each type's containment edge."""
        if not self.references:
            return

        # Same-file partial declarations share one graph ID. Keep earlier clauses
        # visible to overload checks even if the final part has no base list.
        for key in self.references:
            parts = self.parts[key]
            if len(parts) < 2 or key not in graph.nodes:
                continue
            attrs = [dict(part.attributes) for part in parts]
            if all(a.get("csharp_partial") for a in attrs):
                combined = dict(graph.nodes[key].attributes)
                combined["csharp_bases"] = json.dumps(
                    [name for a in attrs for name in json.loads(str(a.get("csharp_bases", "[]")))]
                )
                if any(a.get("csharp_optional_base_alias") for a in attrs):
                    combined["csharp_optional_base_alias"] = True
                graph.nodes[key] = replace(graph.nodes[key], attributes=tuple(combined.items()))

        def nesting(key: str) -> int:
            scope = self.references[key][0][0]
            return key.partition(":")[2].removeprefix(scope.path + ".").count(".")

        # Resolve enclosing classes first. Their bases may declare protected nested types.
        resolved = {
            key: self._edges(graph.nodes[key], graph)
            for key in sorted(self.references, key=nesting)
            if key in graph.nodes
        }
        edges = []
        for edge in graph.edges:
            edges.append(edge)
            if edge.kind == EdgeKind.CONTAINS:
                edges.extend(resolved.pop(edge.target_id, ()))
        graph.edges[:] = edges
