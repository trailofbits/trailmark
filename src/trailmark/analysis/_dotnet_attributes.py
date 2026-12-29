"""Resolve the written type of a .NET method attribute in its source scope."""

from __future__ import annotations

from dataclasses import dataclass, field

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import node_text


def _name(text: str, *, vb: bool) -> str:
    parts = text.split(".")
    if vb:
        return ".".join(part.strip().strip("[]") for part in parts).casefold()
    return ".".join(part.strip().removeprefix("@") for part in parts)


@dataclass
class _Scope:
    aliases: dict[str, str | None] = field(default_factory=dict)
    namespaces: set[str] = field(default_factory=set)

    def add_imports(self, scope: Node, *, vb: bool) -> None:
        local: dict[str, str | None] = {}
        for directive in scope.named_children:
            if directive.type not in {"using_directive", "imports_statement"}:
                continue
            if directive.has_error or any(c.type == "static" for c in directive.children):
                continue
            alias = None
            for index, child in enumerate(directive.children):
                if not child.is_named or child.is_extra:
                    continue
                if directive.field_name_for_child(index) in {"name", "alias"}:
                    alias = _name(node_text(child), vb=vb)
                    continue
                target = _name(node_text(child), vb=vb).removeprefix(
                    "global." if vb else "global::"
                )
                if alias is None:
                    self.namespaces.add(target)
                elif local.setdefault(alias, target) != target:
                    local[alias] = None
                alias = None
        # A namespace-local alias hides an outer alias only within this scope.
        self.aliases.update(local)


_SCOPES = {"compilation_unit", "source_file", "namespace_declaration", "namespace_block"}


def _scope(scope: Node, *, vb: bool) -> _Scope:
    result = _Scope()
    parents = []
    owner: Node | None = scope
    while owner:
        if owner.type in _SCOPES:
            parents.append(owner)
        owner = owner.parent
    namespace = ""
    for item in reversed(parents):
        result.add_imports(item.child_by_field_name("body") or item, vb=vb)
        declaration = item
        if item.type == "compilation_unit":
            declaration = next(
                (n for n in item.named_children if n.type == "file_scoped_namespace_declaration"),
                item,
            )
        name = declaration.child_by_field_name("name")
        if name is not None:
            namespace = (namespace + "." if namespace else "") + _name(node_text(name), vb=vb)
            result.namespaces.add(namespace)
    return result


class DotnetAttributes:
    """Keep C# and VB imports separate even in a mixed-language graph."""

    def __init__(self) -> None:
        self._types: set[tuple[bool, str]] = set()
        self._scopes: dict[Node, _Scope] = {}

    def collect(self, graph: CodeGraph) -> None:
        """An inspected attribute class can hide a framework spelling."""
        for unit in graph.nodes.values():
            if unit.kind != NodeKind.CLASS or not unit.name.casefold().endswith("attribute"):
                continue
            extension = lower_suffix(unit.location.file_path)
            if extension in {".cs", ".vb"}:
                vb = extension == ".vb"
                self._types.add((vb, _name(unit.id.partition(":")[2], vb=vb)))

    def resolve(self, marker: str, method: Node, *, vb: bool) -> str | None:
        text = marker.removeprefix("[").removesuffix("]").partition("(")[0].strip()
        name = _name(text, vb=vb)
        global_prefix = "global." if vb else "global::"
        # C# verbatim attribute names never acquire an implicit Attribute suffix.
        suffix = "attribute" if vb else "Attribute"
        verbatim = not vb and text.replace("::", ".").rpartition(".")[2].strip().startswith("@")
        if name.startswith(global_prefix):
            return (
                None if verbatim and not name.endswith(suffix) else name.removeprefix(global_prefix)
            )
        owner = method.parent
        while owner is not None and owner.type not in _SCOPES:
            owner = owner.parent
        if owner is None:
            return None
        if owner not in self._scopes:
            self._scopes[owner] = _scope(owner, vb=vb)
        scope = self._scopes[owner]
        if not vb:
            name = name.replace("::", ".", 1)
        head, dot, rest = name.partition(".")
        if verbatim and not name.endswith(suffix) and (dot or head not in scope.aliases):
            return None
        if not dot and not verbatim and head + suffix in scope.aliases:
            if head in scope.aliases:
                return None
            return scope.aliases[head + suffix]
        if head in scope.aliases:
            target = scope.aliases[head]
            return target + dot + rest if target else None
        if not dot:
            full = name if name.endswith(suffix) else name + suffix
            if (vb, full) in self._types or any(
                (vb, f"{package}.{full}") in self._types for package in scope.namespaces
            ):
                return None
        return name
