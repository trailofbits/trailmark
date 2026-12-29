"""Resolve names affected by VB.NET nested type declarations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from tree_sitter import Node

from trailmark.analysis.proxies import materialize_type_use_edges, unit_type_refs
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation
from trailmark.parsers._common import first_child_by_type, node_text

_PRIMITIVES = frozenset(
    {
        "boolean",
        "byte",
        "sbyte",
        "char",
        "date",
        "decimal",
        "double",
        "integer",
        "long",
        "object",
        "short",
        "single",
        "string",
        "uinteger",
        "ulong",
        "ushort",
    }
)


def _key(name: str) -> str:
    return ".".join(part.strip().strip("[]").casefold() for part in name.split("."))


class NestedTypes:
    """Retain lexical scopes until all selected files have been inspected."""

    def __init__(self) -> None:
        self.damaged: set[str] = set()
        self.parents: dict[str, str] = {}
        self.scopes: dict[str, str] = {}
        self.types: set[str] = set()
        self.modules: set[str] = set()
        self.names: set[str] = set()
        self.declared: dict[str, list[str]] = defaultdict(list)
        self.promoted: dict[str, list[str]] = defaultdict(list)
        self.restricted: dict[str, str] = {}
        self.parameters: dict[str, set[str]] = {}
        self.heritage: dict[SourceLocation, str] = {}

    def scope(self, node: Node, ident: str, owner: str) -> None:
        self.parents[ident] = owner
        params = first_child_by_type(node, "type_parameters")
        if params is not None:
            self.parameters[ident] = {
                _key(node_text(name))
                for item in params.named_children
                if (name := item.child_by_field_name("name")) is not None
            }

    def declare(self, node: Node, ident: str, owner: str, name: str) -> None:
        self.scope(node, ident, owner)
        key = _key(name)
        path = f"{self.scopes.get(owner, '')}.{key}".lstrip(".")
        self.scopes[ident] = path
        if node.type == "namespace_block":
            return
        self.types.add(ident)
        self.declared[path].append(ident)
        if node.type == "module_block":
            self.modules.add(ident)
        if owner not in self.types:
            return
        self.names.add(key)
        mods = node.child_by_field_name("modifiers")
        flags = set(node_text(mods).casefold().split()) if mods is not None else set()
        if flags & {"private", "protected"}:
            self.restricted[ident] = owner
        elif owner in self.restricted:
            self.restricted[ident] = self.restricted[owner]
        elif owner in self.modules:
            # A standard module also contributes members to its namespace.
            namespace = self.scopes.get(self.parents[owner], "")
            self.promoted[f"{namespace}.{key}".lstrip(".")].append(ident)

    def affects(self, raw: str) -> bool:
        return _key(raw).rsplit(".", 1)[-1] in self.names

    def resolve(self, owner: str, raw: str) -> str | None:
        """Look outwards, stopping at an ambiguous or hidden declaration."""
        module = owner.partition(":")[0]
        if module in self.damaged or raw.casefold() in _PRIMITIVES:
            return None
        name = _key(raw)
        scope = owner
        if name.startswith("global.") and not raw.startswith("["):
            name = name.removeprefix("global.")
            scope = module
        first = name.partition(".")[0]
        while scope:
            if first in self.parameters.get(scope, ()):
                return None
            if scope in self.scopes or scope == module:
                prefix = self.scopes.get(scope, "")
                path = f"{prefix}.{name}".lstrip(".")
                candidates = self.declared.get(path) or self.promoted.get(path)
                if candidates:
                    if len(candidates) != 1:
                        return None
                    target = candidates[0]
                    if target.partition(":")[0] in self.damaged or self.parameters.get(target):
                        return None
                    restricted = self.restricted.get(target)
                    if (
                        restricted
                        and owner != restricted
                        and not owner.startswith(restricted + ".")
                    ):
                        return None
                    return target
                if f"{prefix}.{first}".lstrip(".") in self.declared:
                    return None
            scope = self.parents.get(scope, "")
        return None

    def link(self, graph: CodeGraph) -> None:
        """Replace basename guesses only for names introduced by nested types."""
        if not self.names:
            return
        materialize_type_use_edges(graph)
        graph._parse_state.resolved_type_files.update(
            n.location.file_path for n in graph.nodes.values()
        )
        edges = []
        for edge in graph.edges:
            if edge.kind == EdgeKind.TYPE_USES and self.affects(graph.nodes[edge.target_id].name):
                continue
            if edge.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS} and edge.location:
                raw = self.heritage[edge.location]
                if self.affects(raw):
                    target = self.resolve(self.parents[edge.source_id], raw)
                    interface = (
                        edge.kind == EdgeKind.IMPLEMENTS
                        or graph.nodes[edge.source_id].kind == NodeKind.INTERFACE
                    )
                    expected = NodeKind.INTERFACE if interface else NodeKind.CLASS
                    if (
                        target is None
                        or target in self.modules
                        or graph.nodes[target].kind != expected
                    ):
                        continue
                    edge = replace(edge, target_id=target, attributes=(("exact_target", True),))
            edges.append(edge)
        for owner in graph.nodes.values():
            seen: set[str] = set()
            for ref in unit_type_refs(owner):
                if not self.affects(ref.name):
                    continue
                target = self.resolve(owner.id, ref.name)
                if target is not None and target not in self.modules and target not in seen:
                    edges.append(
                        CodeEdge(
                            owner.id,
                            target,
                            EdgeKind.TYPE_USES,
                            attributes=(("type_name", ref.name),),
                        )
                    )
                    seen.add(target)
        graph.edges[:] = edges
