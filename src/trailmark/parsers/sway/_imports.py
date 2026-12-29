"""Resolve Sway submodule references using only explicitly selected sources."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

from tree_sitter import Node

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import descendants


@dataclass
class _Scope:
    names: dict[str, str | None] = field(default_factory=dict)
    wildcards: set[str] = field(default_factory=set)
    bindings: dict[str, int] = field(default_factory=dict)

    def add(self, argument: Node) -> None:
        pending = [(argument, "")]
        while pending:
            item, prefix = pending.pop()
            if item.type == "scoped_use_list":
                path = item.child_by_field_name("path")
                group = item.child_by_field_name("list")
                if path and group:
                    base = prefix + node_text(path) + "::"
                    pending.extend((child, base) for child in group.named_children)
            elif item.type == "use_wildcard":
                self.wildcards.add(prefix + node_text(item).removesuffix("*"))
            else:
                alias = item.child_by_field_name("alias")
                path = item.child_by_field_name("path") if alias else item
                if path and path.type in {"identifier", "scoped_identifier"}:
                    value = prefix + node_text(path)
                    name = node_text(alias) if alias else value.rpartition("::")[2]
                    self.names[name] = value if self.names.get(name, value) == value else None


def _lookup(site: Node, name: str, scopes: dict[int, _Scope]) -> str | None:
    if name.startswith("::"):
        return name
    first, _, rest = name.partition("::")
    current = site.parent
    while current:
        if scope := scopes.get(current.id):
            # A name introduced by a let is unavailable in its own initializer.
            if first in scope.bindings and scope.bindings[first] <= site.start_byte:
                return None
            if first in scope.names:
                return None if rest else scope.names[first]
            if scope.wildcards and not rest:
                if len(scope.wildcards) == 1:
                    return next(iter(scope.wildcards)) + name
                return None
        current = current.parent
    return name if rest else None


@dataclass
class _Module:
    ident: str
    library: bool = False
    functions: dict[str, int] = field(default_factory=dict)
    traits: set[str] = field(default_factory=set)
    children: dict[str, bool] = field(default_factory=dict)

    def collect(self, root: Node, imports: _Scope) -> None:
        items = root.named_children
        counts = Counter(
            node_text(name) for node in items if (name := node.child_by_field_name("name"))
        )
        for item in items:
            if item.type == "program_type":
                self.library = item.children[0].type == "library"
            if item.type == "use_declaration" and (arg := item.child_by_field_name("argument")):
                imports.add(arg)
            name = item.child_by_field_name("name")
            if not name or counts[key := node_text(name)] != 1:
                continue
            public = any(c.type == "visibility_modifier" for c in item.named_children)
            if item.type == "mod_item":
                self.children[key] = public
            elif public and item.type == "function_item":
                if params := item.child_by_field_name("parameters"):
                    self.functions[key] = sum(p.type == "parameter" for p in params.named_children)
            elif public and item.type == "trait_item":
                self.traits.add(key)


class LocalModules:
    """Stage names and locations, without retaining a syntax tree per file."""

    def __init__(self) -> None:
        self.modules: dict[Path, _Module] = {}
        self.calls: dict[SourceLocation, tuple[str, int]] = {}
        self.implementations: dict[SourceLocation, str] = {}

    def record(self, root: Node, ident: str, path: str) -> None:
        module = self.modules[Path(path)] = _Module(ident)
        scopes = {root.id: _Scope()}
        module.collect(root, scopes[root.id])
        if not module.children:
            return
        # A preorder walk sees block imports and shadowing declarations before
        # the calls they affect. A sibling block never shares the same scope.
        for node in descendants(root):
            parent = node.parent
            if node.type == "use_declaration" and parent and parent.type == "block":
                if arg := node.child_by_field_name("argument"):
                    scopes.setdefault(parent.id, _Scope()).add(arg)
            elif node.type in {"let_declaration", "parameter"} and parent:
                if pattern := node.child_by_field_name("pattern"):
                    owner = parent.parent if parent.type == "parameters" else parent
                    if owner:
                        scope = scopes.setdefault(owner.id, _Scope())
                        for binding in (pattern, *descendants(pattern)):
                            if binding.type == "identifier":
                                scope.bindings.setdefault(node_text(binding), node.end_byte)
            elif node.type == "call_expression":
                fn = node.child_by_field_name("function")
                args = node.child_by_field_name("arguments")
                if not fn or not args or fn.type not in {"identifier", "scoped_identifier"}:
                    continue
                if symbol := _lookup(node, node_text(fn), scopes):
                    count = sum("comment" not in a.type for a in args.named_children)
                    self.calls[make_location(node, path)] = symbol, count
            elif node.type == "impl_item":
                trait = node.child_by_field_name("trait")
                owner = node.child_by_field_name("type")
                body = node.child_by_field_name("body")
                if trait and owner and body and node_text(owner) == "Contract":
                    base = trait.child_by_field_name("type") or trait
                    if symbol := _lookup(node, node_text(base), scopes):
                        for method in body.named_children:
                            if method.type == "function_item":
                                self.implementations[make_location(method, path)] = symbol

    def link(self, graph: CodeGraph) -> None:
        # Program roots declare siblings. A submodule's children live under
        # its own module directory, not beside the program root.
        children = {
            path.with_name(name + ".sw")
            for path, module in self.modules.items()
            for name in module.children
        }
        for path in self.modules:
            parent = self.modules.get(path.parent.parent / (path.parent.name + ".sw"))
            if parent and path.stem in parent.children:
                children.add(path)

        def provider(location: SourceLocation, symbol: str) -> tuple[_Module, str] | None:
            file = Path(location.file_path)
            if file in children and symbol.startswith("::"):
                return None
            *parts, name = symbol.removeprefix("::").split("::")
            if not parts:
                return None
            module = self.modules[file]
            folder = file.with_suffix("") if file in children else file.parent
            for i, child in enumerate(parts):
                if child not in module.children or (i and not module.children[child]):
                    return None
                candidate = self.modules.get(folder / (child + ".sw"))
                if not candidate or not candidate.library:
                    return None
                module = candidate
                folder = folder / child
            return module, name

        for i, edge in enumerate(graph.edges):
            if edge.kind != EdgeKind.CALLS or edge.target_id in graph.nodes or not edge.location:
                continue
            if call := self.calls.get(edge.location):
                symbol, count = call
                if binding := provider(edge.location, symbol):
                    module, name = binding
                    target = graph.nodes.get(f"{module.ident}:{name}")
                    if (
                        module.functions.get(name) == count
                        and target
                        and target.kind == NodeKind.FUNCTION
                    ):
                        graph.edges[i] = replace(
                            edge, target_id=target.id, confidence=EdgeConfidence.INFERRED
                        )
        for ident, unit in graph.nodes.items():
            if unit.kind != NodeKind.METHOD:
                continue
            interface = self.implementations.get(unit.location)
            if interface and (binding := provider(unit.location, interface)):
                module, name = binding
                if name in module.traits:
                    attrs = dict(unit.attributes)
                    attrs["sway_abi"] = False
                    graph.nodes[ident] = replace(unit, attributes=tuple(attrs.items()))
